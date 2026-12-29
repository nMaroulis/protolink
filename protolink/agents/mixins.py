"""Reusable behavior mixins for the public Agent class.

These mixins keep the public :class:`protolink.agents.Agent` API stable while separating independent responsibilities
such as lifecycle, control-plane operations, tools, registry communication, configuration and serialization.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, Literal, TypeVar, cast, overload

from protolink.agents._roster import default_agent_session
from protolink.client import AgentClient, RegistryClient
from protolink.core.actions import RunAction
from protolink.core.cancellation import CancellationToken, TaskCancellationRequest
from protolink.core.events import EventSink, RunEvent
from protolink.core.execution import closing_stream, isolate_event_sink
from protolink.core.invocation import prepare_task, response_content
from protolink.core.policy import ActionAuthorization, CapabilityPolicy
from protolink.core.run_context import RunBudget, RunContext
from protolink.core.workers import SyncExecution, sync_execution_scope
from protolink.discovery.registry import Registry
from protolink.llms._connection import connection_config
from protolink.llms.base import LLM
from protolink.llms.compaction import HistoryCompactionRequest, HistoryCompactionResult, HistoryCompactionStrategy
from protolink.logging import get_agent_farewell, get_agent_greeting
from protolink.models import AgentCard, AgentSkill, Message, Task
from protolink.rag import Citation, Knowledge, RAGAnswer, Retriever, SearchHit
from protolink.security.tls import TLSConfig
from protolink.server import AgentServer
from protolink.state.operations import StateOperationRequest, StateOperationResult, StateStoreReport
from protolink.storage import Storage
from protolink.telemetry.base import Telemetry
from protolink.tools import ActionBuilder, BaseTool, Tool
from protolink.tools.schema import validate_tool_args
from protolink.transport import Transport, TransportConfig, get_transport
from protolink.types import TransportType
from protolink.utils.renderers.chat import to_chat_html
from protolink.utils.renderers.status import to_status_html

from ._deps import require_yaml
from ._typing import _AgentMixinBase
from .helpers import _coerce_state_operation_request

if TYPE_CHECKING:
    from protolink.agents.base import Agent
    from protolink.agents.worker_tools import WorkerTool
    from protolink.client.peer import AgentPeer
    from protolink.core.redaction import RedactionPolicy
    from protolink.runtime import RunHandle
    from protolink.storage.run_store import RunStore
    from protolink.tools.adapters import MCPToolAdapter

AgentSerializationT = TypeVar("AgentSerializationT", bound="AgentSerializationMixin")
ToolCallableT = TypeVar("ToolCallableT", bound=Callable[..., Any])
ResponseT = TypeVar("ResponseT")


class AgentLifecycleMixin(_AgentMixinBase):
    """Starts, stops and tears down the embedded server runtime."""

    async def _serve(self, *, register: bool = True) -> None:
        """Initialize and start the agent runtime.

        This method performs agent startup operations such as:
        - starting the transport/server
        - registering the agent to the registry
        - initializing runtime state

        This method does NOT:
        - block indefinitely
        - manage event loops
        - handle threading
        - detect execution environments

        It is the internal async startup primitive used by the public `start()` API.

        Args:
            register: If True, registers the agent with the configured registry.

        Raises:
            Exception: Propagates unexpected startup or registration errors.
        """

        # Start server
        if self._server:
            try:
                await self._server.start()
            except Exception as e:
                self._logger.exception(f"Unexpected error during server start: {e}")
                raise

        # Register agent
        if register and self.registry_client:
            try:
                await self.registry_client.register(self.card)
                self._logger.info(f"Registered to registry at {self.registry_client.url}")
                self._start_registry_heartbeat()
            except ConnectionError as e:
                self._logger.exception(
                    f"Failed to register to registry: {e}. Agent will continue running but won't be discoverable."
                )
            except Exception as e:
                self._logger.exception(f"Unexpected error during registry registration: {e}")

        self.start_time = time.time()

    async def _serve_forever(self) -> None:
        """Keep the agent runtime alive until cancellation.

        This method blocks indefinitely and gracefully shuts down the agent when cancellation occurs.
        """

        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self._logger.info(f"Agent '{self.card.name}' shutting down...")
            await self._stop()
            self._logger.info(get_agent_farewell(self.card.name))

    def _start_registry_heartbeat(self) -> None:
        """Start the optional registry heartbeat loop after registration."""
        if self._registry_heartbeat_interval is None or self.registry_client is None:
            return
        if self._registry_heartbeat_task is not None and not self._registry_heartbeat_task.done():
            return
        self._registry_heartbeat_task = asyncio.create_task(self._registry_heartbeat_loop())

    async def _registry_heartbeat_loop(self) -> None:
        """Keep this agent's registry entry alive until shutdown."""
        assert self.registry_client is not None
        interval = max(float(self._registry_heartbeat_interval or 0), 0.1)
        try:
            while True:
                await asyncio.sleep(interval)
                await self.registry_client.heartbeat(self.card.url)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._logger.debug(f"Registry heartbeat failed for {self.card.url}: {exc}")
            self._registry_heartbeat_task = asyncio.create_task(self._registry_heartbeat_loop())

    async def _stop(self) -> None:
        """Internal async shutdown primitive."""

        # Guard against double stop
        if getattr(self, "_stopped", False):
            return
        self._stopped = True

        try:
            if self._registry_heartbeat_task and not self._registry_heartbeat_task.done():
                self._registry_heartbeat_task.cancel()
                await asyncio.gather(self._registry_heartbeat_task, return_exceptions=True)
            self._registry_heartbeat_task = None

            # 1. Unregister from registry first (while transport is still alive)
            if self.registry_client:
                try:
                    # We use a short timeout for unregistration during shutdown
                    await asyncio.wait_for(self.registry_client.unregister(self.card.url), timeout=2.0)
                except Exception as e:
                    self._logger.debug(f"Failed to unregister from registry during shutdown: {e}")

            # 2. Stop server and transport
            if self._server:
                await self._server.stop()
        finally:
            # Python threads cannot be terminated. Stop admitting work without
            # blocking shutdown on calls whose canceled awaiters already left.
            self._sync_workers.close()

    def start(
        self,
        *,
        register: bool = True,
        background: bool = False,
    ) -> None:
        """Start the agent runtime and initialize outbound/inbound communications.

        This is the primary public entrypoint for running the agent. It is designed to be environment-agnostic, working
        seamlessly in:
        - standard scripts
        - async applications
        - background threads
        - Jupyter notebooks (interactive environments)


        **Technical Note on Lifecycle Orchestration:**
        Protolink handles the transition between synchronous and asynchronous contexts using a dual-mode execution
        strategy:

        1. **Deterministic Background Mode (``background=True``):** Starts a dedicated thread with its own ``asyncio``
           event loop. To prevent race conditions, this method utilizes a ``threading.Event`` to block the caller until
           the background agent is fully initialized, registered and ready to receive traffic. Any startup failures
           (e.g., port collisions) are captured and re-raised in the caller thread.

        2. **Blocking Mode (``background=False``):** Utilizes ``asyncio.run()`` to take over the main thread's
           execution. This is the recommended pattern for standalone agent scripts.

        Args:
            register: If True, registers the agent with the configured registry upon startup.
            background: Controls execution mode. If True, returns immediately after startup.

        Notes:
            - Safe to call in any environment.
            - Re-raises background startup exceptions in the main thread.
        """

        async def _lifecycle():
            try:
                self._logger.info(get_agent_greeting(self.card.name))
                await self._serve(register=register)
                # Signal that startup completed successfully if in background mode
                if hasattr(self, "_ready_event"):
                    self._ready_event.set()
                await self._serve_forever()
            except Exception as e:
                # Store startup failure so the main thread can re-raise it
                self._startup_exception = e
                # Unblock waiting thread even on failure if in background mode
                if hasattr(self, "_ready_event"):
                    self._ready_event.set()
                raise

        if background:
            self._ready_event = threading.Event()
            self._startup_exception = None

            def _thread_target():
                self._loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)

                self._background_task = self._loop.create_task(_lifecycle())

                try:
                    self._loop.run_until_complete(self._background_task)
                finally:
                    # Cancel pending tasks cleanly
                    pending = asyncio.all_tasks(self._loop)

                    for task in pending:
                        task.cancel()

                    if pending:
                        self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))

                    self._loop.close()

            self._thread = threading.Thread(
                target=_thread_target,
                daemon=False,
            )
            self._thread.start()
            # Wait until Agent startup completes
            ready = self._ready_event.wait(timeout=10)

            if not ready:
                self._logger.warning(f"Agent '{self.card.name}' background thread took more than 10s to start.")

            # Re-raise startup exceptions in caller thread
            if self._startup_exception is not None:
                raise self._startup_exception

            return
        # Blocking mode
        try:
            loop = asyncio.get_running_loop()
            if loop.is_running():
                self._logger.error(
                    "Agent.start() called in blocking mode from within an active event loop. "
                    "This will block the loop. Use \033[1mbackground=True\033[22m instead."
                )
        except RuntimeError:
            pass

        asyncio.run(_lifecycle())
        return

    def stop(self) -> None:
        """Stop the agent runtime and orchestrate a graceful teardown.

        This method automatically handles shutdown across across all supported execution environments:
        - scripts
        - async environments
        - background threads
        - Jupyter notebooks

        It is specifically designed to safely terminate agents started with ``background=True``.

        **Technical Note on Thread-Safe Teardown:**
        When an agent is running in a background thread, its lifecycle is managed by a private event loop. To stop it
        from the main thread, we utilize ``call_soon_threadsafe`` to inject a cancellation request into the background
        loop. This triggers a ``CancelledError`` within the ``_lifecycle()`` coroutine, allowing it to execute its
        ``finally`` blocks which perform critical cleanup like closing the transport and stopping the ASGI server.

        The subsequent ``join(timeout=10)`` synchronizes the main thread with the background thread's exit. This ensures
        that the caller doesn't proceed (or the process doesn't exit) while the background server is still in the middle
        of a graceful port release or connection drain.

        Notes:
            - Safe to call multiple times.
            - Blocks the main thread briefly to ensure deterministic cleanup.
        """

        # Background thread mode
        if self._loop and self._loop.is_running():
            if self._background_task and not self._background_task.done():
                self._loop.call_soon_threadsafe(self._background_task.cancel)

        # Wait for the thread to fully exit before returning,
        # so the process doesn't die while uvicorn is still cleaning up
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)


class AgentControlPlaneMixin(_AgentMixinBase):
    """Exposes cancellation, history compaction and persistent-state controls."""

    @property
    def active_task_ids(self) -> tuple[str, ...]:
        """Return task IDs currently executing on this Agent.

        This is a process-local runtime view intended for diagnostics and control planes. Completed tasks are removed
        immediately and should be retrieved from application storage rather than this active registry.
        """
        return self._task_executions.task_ids

    def get_cancellation_token(self, task_id: str) -> CancellationToken | None:
        """Return the live cooperative token for an active task.

        Custom handlers may use this token to add cancellation checkpoints inside long-running loops. The token is never
        serialized into ``Task`` or ``RunContext``.
        """
        return self._task_executions.get_token(task_id)

    async def cancel_task(
        self,
        request: str | TaskCancellationRequest,
        reason: str | None = None,
    ) -> Task:
        """Request best-effort cancellation of an active task.

        Cancellation updates both the protocol ``Task`` state and serialized ``RunContext``, then interrupts the owning
        ``asyncio.Task`` at its next await point. Synchronous functions and already-issued external side effects may not
        be immediately stoppable.

        Args:
            request: Active task ID or a typed A2A-style cancellation request.
            reason: Optional reason used when ``request`` is a task ID. When a typed request is supplied, an explicit
                argument takes precedence.

        Returns:
            The active task after its state changes to ``canceled``.

        Raises:
            TaskNotFoundError: The task is not active on this Agent.
            TaskNotCancelableError: The task already reached a terminal state.
        """
        if isinstance(request, TaskCancellationRequest):
            task_id = request.id
            cancel_reason = reason if reason is not None else request.reason
        else:
            task_id = request
            cancel_reason = reason
        return self._task_executions.cancel(task_id, cancel_reason)

    async def compact_history(
        self,
        request: HistoryCompactionRequest | dict[str, Any] | None = None,
    ) -> HistoryCompactionResult:
        """Compact this agent's LLM history through a control-plane request.

        This method backs the ``/llm/history/compact`` endpoint and the matching ``AgentClient`` request spec. It is
        intentionally outside ``Task`` execution and outside ``LLM.infer()``, so compaction is never advertised to the
        model as a tool and never consumes prompt budget.

        When ``request.session_id`` is provided and conversation state is enabled, the session history is loaded before
        compaction and saved afterward. The operation is authorized through the ``llm.history.compact`` runtime
        capability before any history mutation.
        """
        if self.llm is None:
            raise RuntimeError("Agent has no LLM but received a history compaction request")

        if request is None:
            active_request = HistoryCompactionRequest()
        elif isinstance(request, HistoryCompactionRequest):
            active_request = request
        elif isinstance(request, dict):
            active_request = HistoryCompactionRequest.from_dict(request)
        else:
            raise TypeError("history compaction request must be a HistoryCompactionRequest or dictionary")
        context = RunContext(
            session_id=active_request.session_id,
            agent_chain=[self.card.name],
        )
        action = RunAction(
            kind="llm.history.compact",
            name="compact_history",
            payload={"arguments": active_request.to_dict()},
            capabilities=frozenset({"llm.history.compact"}),
            description="Compact this agent's LLM conversation history.",
        )
        authorization = await self.authorize_action(action, context)
        arguments = authorization.action.payload.get("arguments", active_request.to_dict())
        if not isinstance(arguments, dict):
            raise TypeError("History compaction action payload.arguments must be a dictionary")
        authorized_request = HistoryCompactionRequest.from_dict(arguments)

        session_id = authorized_request.session_id
        if session_id and self._state.conversation:
            self.llm.history = self._state.conversation.get_history(
                session_id,
                default_system_prompt=self.llm.system_prompt,
            )

        result = self.llm.compact_history(
            authorized_request.strategy,
            max_messages=authorized_request.max_messages,
            max_tokens=authorized_request.max_tokens,
            preserve_recent=authorized_request.preserve_recent,
            summary_max_tokens=authorized_request.summary_max_tokens,
        )

        if session_id and self._state.conversation:
            self._state.conversation.save_history(session_id, self.llm.history)

        return result

    async def describe_state(
        self,
        request: str | StateOperationRequest | dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        stores: tuple[str, ...] | list[str] | None = None,
        include_data: bool | None = None,
    ) -> StateOperationResult:
        """Describe enabled state stores through the control plane.

        This method reports what state stores are enabled and, for conversation state, whether a specific session
        exists. It does not expose a model tool and does not mutate state.
        """
        active_request = _coerce_state_operation_request(
            request,
            session_id=session_id,
            stores=stores,
            include_data=include_data,
        )
        authorized_request = await self._authorize_state_operation(
            "describe",
            "describe_state",
            active_request,
            capabilities=frozenset({"state.describe"}),
            description="Describe this agent's persistent state.",
        )
        return self._state.describe(authorized_request)

    async def reset_state(
        self,
        request: str | StateOperationRequest | dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        stores: tuple[str, ...] | list[str] | None = None,
    ) -> StateOperationResult:
        """Reset persistent state and return a structured report.

        Passing a ``session_id`` precisely clears conversation state for that session. Omitting ``session_id`` performs
        a full agent-state reset for all enabled stores. Partial full resets are rejected because the current storage
        abstraction is namespace-based.
        """
        active_request = _coerce_state_operation_request(
            request,
            session_id=session_id,
            stores=stores,
        )
        authorized_request = await self._authorize_state_operation(
            "reset",
            "reset_state",
            active_request,
            capabilities=frozenset({"state.reset"}),
            description="Reset this agent's persistent state.",
        )
        return self._state.reset(authorized_request)

    async def compact_state(
        self,
        request: str | StateOperationRequest | dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        strategy: HistoryCompactionStrategy | None = None,
        max_messages: int | None = None,
        max_tokens: int | None = None,
        preserve_recent: int | None = None,
        summary_max_tokens: int | None = None,
    ) -> StateOperationResult:
        """Compact persistent conversation state and return a state report.

        Conversation state is currently the built-in compactable store. The operation loads the selected session, runs
        the LLM-owned ``HistoryCompactor``, saves the compacted session and reports the before/after counts. Explicit
        keyword arguments override fields on ``request``; omitted keywords preserve request-spec values delivered by
        remote clients.
        """
        active_request = _coerce_state_operation_request(
            request,
            session_id=session_id,
            stores=("conversation",),
            strategy=strategy,
            max_messages=max_messages,
            max_tokens=max_tokens,
            preserve_recent=preserve_recent,
            summary_max_tokens=summary_max_tokens,
        )
        authorized_request = await self._authorize_state_operation(
            "compact",
            "compact_state",
            active_request,
            capabilities=frozenset({"state.compact", "llm.history.compact"}),
            description="Compact this agent's persistent conversation state.",
        )
        return self._compact_state_conversation(authorized_request)

    async def _authorize_state_operation(
        self,
        kind: str,
        name: str,
        request: StateOperationRequest,
        *,
        capabilities: frozenset[str],
        description: str,
    ) -> StateOperationRequest:
        """Authorize a state control-plane operation and return authorized args."""
        context = RunContext(
            session_id=request.session_id,
            agent_chain=[self.card.name],
        )
        action = RunAction(
            kind=f"state.{kind}",
            name=name,
            payload={"arguments": request.to_dict()},
            capabilities=capabilities,
            description=description,
        )
        authorization = await self.authorize_action(action, context)
        arguments = authorization.action.payload.get("arguments", request.to_dict())
        if not isinstance(arguments, dict):
            raise TypeError("State operation action payload.arguments must be a dictionary")
        return StateOperationRequest.from_dict(arguments)

    def _compact_state_conversation(self, request: StateOperationRequest) -> StateOperationResult:
        """Compact one persisted conversation session and build a result."""
        if not request.session_id:
            message = "compact_state requires session_id"
            return StateOperationResult(
                operation="compact",
                stores=(
                    StateStoreReport(
                        name="conversation",
                        enabled=self._state.conversation is not None,
                        error=message,
                    ),
                ),
                errors=({"store": "conversation", "message": message},),
            )

        if self.llm is None:
            message = "Agent has no LLM but received a state compaction request"
            return StateOperationResult(
                operation="compact",
                session_id=request.session_id,
                stores=(
                    StateStoreReport(
                        name="conversation",
                        enabled=self._state.conversation is not None,
                        error=message,
                    ),
                ),
                errors=({"store": "conversation", "message": message},),
            )

        conversation = self._state.conversation
        if conversation is None:
            return StateOperationResult(
                operation="compact",
                session_id=request.session_id,
                stores=(StateStoreReport(name="conversation", enabled=False, error="state store is not enabled"),),
                missing=("conversation",),
            )

        before = self._state.describe(StateOperationRequest(session_id=request.session_id, stores=("conversation",)))
        before_store = before.stores[0] if before.stores else None
        if before_store is None or not before_store.exists:
            return StateOperationResult(
                operation="compact",
                session_id=request.session_id,
                stores=(
                    StateStoreReport(
                        name="conversation",
                        enabled=True,
                        exists=False,
                        error="conversation session not found",
                    ),
                ),
                missing=("conversation",),
            )

        self.llm.history = conversation.get_history(
            request.session_id,
            default_system_prompt=self.llm.system_prompt,
        )
        compaction = self.llm.compact_history(
            request.strategy,
            max_messages=request.max_messages,
            max_tokens=request.max_tokens,
            preserve_recent=request.preserve_recent,
            summary_max_tokens=request.summary_max_tokens,
        )
        conversation.save_history(request.session_id, self.llm.history)
        after = self._state.describe(StateOperationRequest(session_id=request.session_id, stores=("conversation",)))
        after_store = after.stores[0] if after.stores else None

        report = StateStoreReport(
            name="conversation",
            enabled=True,
            exists=after_store.exists if after_store else True,
            item_count=after_store.item_count if after_store else None,
            message_count=after_store.message_count if after_store else None,
            compacted=True,
            metadata={
                "before": before_store.to_dict(),
                "after": after_store.to_dict() if after_store else None,
                "compaction": compaction.to_dict(),
            },
        )
        return StateOperationResult(
            operation="compact",
            session_id=request.session_id,
            stores=(report,),
            compacted=("conversation",),
        )


class AgentCommunicationMixin(_AgentMixinBase):
    """Handles direct invocation, registry discovery and agent-to-agent calls."""

    async def call_agent(
        self,
        agent_url: str,
        task: Task,
        *,
        protocol: Literal["auto", "protolink", "a2a"] = "auto",
        event_sink: EventSink | None = None,
    ) -> Task:
        """Send a task to another agent.

        Args:
            agent_url: URL of the target agent
            task: Task to send
            protocol: Peer protocol selection. ``"auto"`` preserves native
                ProtoLink calls and discovers A2A-only peers when this agent
                was created with ``a2a=True``.
            event_sink: Optional observer for native worker events. When supplied,
                a native peer advertising streaming on a capable transport is consumed once; otherwise
                the usual task response is used. Observer failures do not invalidate
                execution. A failed or incomplete stream is never resubmitted.

        Returns:
            Task with updated state and response messages

        Raises:
            RuntimeError: If agent has no transport configured
        """
        if not self._client:
            raise RuntimeError("Agent has no transport configured, cannot send tasks.")
        RunContext.ensure_task_context(
            task,
            default_session_id=task.metadata.get("session_id", task.id),
            agent_name=None if RunContext.from_task(task).parent_run_id else self.card.name,
        )
        self._logger.debug(f"Sending to agent {agent_url} the task: {task.to_dict()}")
        selected_protocol = protocol
        if event_sink is not None and self._client.transport.supports_streaming:
            selected_protocol, _ = await self._client._select_protocol(agent_url, protocol)
            if selected_protocol == "protolink":
                card = await self._client.get_agent_card(agent_url)
                if card.capabilities.streaming:
                    return await self._stream_agent_task(agent_url, task, event_sink)
        with isolate_event_sink():
            result: Task = await self._client.send_task(agent_url, task, protocol=selected_protocol)
        self._logger.debug(f"Received response Task from agent {agent_url}: {result.to_dict()}")
        return result

    async def _stream_agent_task(self, agent_url: str, task: Task, sink: EventSink) -> Task:
        """Forward a single native subscription and require the child's terminal task."""
        assert self._client is not None
        result: Task | None = None
        context = RunContext.from_task(task)
        async with closing_stream(self._client.send_task_streaming(agent_url, task)) as stream:
            async for raw in stream:
                event = RunEvent.from_task_event(raw, context=context)
                data = event.payload.get("metadata", {}).get("task")
                if event.type == "task.status" and event.final and event.task_id == task.id and isinstance(data, dict):
                    result = Task.from_dict(data)
                try:
                    await sink.emit(event)
                except Exception:
                    # Observation cannot turn a completed worker effect into failure.
                    pass
        if result is None:
            raise RuntimeError("Delegated stream ended without a final task; remote effects are unknown")
        return result

    async def send_message_to(
        self,
        agent_url: str,
        message: Message,
        *,
        protocol: Literal["auto", "protolink", "a2a"] = "auto",
    ) -> Message:
        """Send a message to another agent.

        Args:
            agent_url: URL of the target agent
            message: Message to send

        Returns:
            Response message

        Raises:
            RuntimeError: If agent has no transport configured
        """
        if not self._client:
            raise RuntimeError("Agent has no transport configured, cannot send messages.")
        return await self._client.send_message(agent_url, message, protocol=protocol)

    async def invoke(
        self,
        message: str,
        part_type: Literal["tool_call", "infer"] = "infer",
        tool_name: str | None = None,
        tool_args: dict[str, Any] | None = None,
        session_id: str | None = None,
        *,
        budget: RunBudget | None = None,
        context: RunContext | None = None,
    ) -> Any:
        """Process a message and return its final response content.

        The task runs through :meth:`run_task`, including cancellation and
        persistence for custom handlers. Use ``run_task`` directly when the
        caller needs the full task instead of only its final part.

        Args:
            message: Inference prompt; unused in tool-call mode.
            part_type: Execute inference or an explicit tool call.
            tool_name: Registered tool name for tool-call mode.
            tool_args: Keyword arguments for tool-call mode.
            session_id: Conversation partition. The default shares history
                when conversation state is enabled; pass a distinct ID for
                each independent conversation.
            budget: Optional run limits, overriding the supplied context's budget.
            context: Explicit permissions, tracing and run controls. Copied before
                use. An explicit session_id overrides its session; otherwise the
                context session or legacy ``invocation_session_id`` is used.
                Shared-memory swarms default to a fresh task session.

        Returns:
            Final part content, including ``ToolOutput`` for tool calls.
            Empty strings, zero, false and empty collections are preserved.
            Returns ``"No response generated"`` only when no response content
            was produced. Use ``call_tool`` for a tool's raw return value.

        Raises:
            ValueError: The part type is unsupported.
            TaskExecutionError: The returned task failed or was canceled.
                Handler, provider and policy exceptions propagate unchanged.
        """
        # Create a task with the user message
        if part_type == "infer":
            task = Task.create_infer(prompt=message)
        elif part_type == "tool_call":
            task = Task.create_tool_call(tool_name=tool_name if tool_name else "", args=tool_args)
        else:
            raise ValueError(f"Unsupported part type: {part_type}")

        prepare_task(
            task,
            session_id=session_id,
            budget=budget,
            context=context,
            default_session_id=default_agent_session(self),
        )
        request_item_ids = {item.id for item in [*task.messages, *task.artifacts]}

        # Process the task
        result_task = await self.run_task(task)
        from protolink.core.durable import RunInterrupted
        from protolink.core.task import TaskState

        if result_task.state is TaskState.INPUT_REQUIRED and "interruption" in result_task.metadata:
            raise RunInterrupted(result_task)
        result_task.raise_for_status()
        last_part = response_content(result_task, request_item_ids)
        return last_part if last_part is not None else "No response generated"

    def start_run(
        self,
        prompt: str | Task,
        *,
        session_id: str | None = None,
        budget: RunBudget | None = None,
        context: RunContext | None = None,
        store: RunStore | None = None,
        redaction_policy: RedactionPolicy | None = None,
    ) -> RunHandle:
        """Start one local run and return its events, result, report and cancellation handle.

        Args:
            prompt: Inference prompt, or a fully configured Task (including tool calls).
            session_id: Conversation partition; prompt calls default to ``invocation_session_id``.
            budget: Optional limits overriding the context budget.
            context: Copied run controls; omitted controls retain an existing Task's context.
            store: Report store; defaults to the agent's run_store.
            redaction_policy: Optional redaction for recorded events and reports.

        Requires an active asyncio loop. No server is started. ``handle.chunks()``
        yields raw model fragments, which can be JSON; ``await handle.result()``
        returns a RunResult with the terminal status, output and report. Use
        ``await handle.cancel()`` to stop work, even after leaving an iterator.
        """
        from protolink.runtime import RunHandle

        task = Task.create_infer(prompt=prompt) if isinstance(prompt, str) else prompt
        prepare_task(
            task,
            session_id=session_id,
            budget=budget,
            context=context,
            default_session_id=default_agent_session(self) if isinstance(prompt, str) else None,
        )
        return RunHandle.start(cast("Agent", self), task, store=store, redaction_policy=redaction_policy)

    def peer(self, target: str | AgentCard, *, protocol: Literal["auto", "protolink", "a2a"] = "auto") -> AgentPeer:
        """Bind a peer URL, card, or registry name without making a request.

        The returned peer offers invoke, invoke_typed, call_tool and run_task,
        plus a sync facade. Registry names must resolve to exactly one agent.
        Calls use this agent's existing transport, credentials and protocol.
        """
        from protolink.client.peer import AgentPeer

        if self._client is None:
            raise RuntimeError("Agent.peer requires a configured transport")
        return AgentPeer(
            self._client,
            target,
            registry=self.registry_client,
            protocol=protocol,
            sender=self.call_agent,
        )

    async def invoke_typed(
        self,
        message: str,
        response_model: type[ResponseT],
        *,
        max_attempts: int = 1,
        session_id: str | None = None,
        budget: RunBudget | None = None,
        context: RunContext | None = None,
    ) -> ResponseT:
        """Request JSON and return a response validated against a Python type.

        Args:
            message: Prompt to augment with the response type's JSON schema.
            response_model: Pydantic model or another type supported by TypeAdapter.
            max_attempts: Total attempts, including the first; defaults to one.
                Values above one explicitly permit another inference after a
                response-validation failure, with corrective feedback. Tools may
                run again. Execution errors and incomplete tasks are never retried.
            session_id: Conversation partition, as in invoke.
            budget: Shared local execution limits across all attempts.
            context: Copied run controls, as in invoke.

        Raises StructuredResponseError with the final task and validation error
        when the response remains invalid. Normal execution exceptions propagate.
        """
        from protolink.flows.responses import invoke_typed

        return await invoke_typed(
            self.run_task,
            message,
            response_model,
            max_attempts=max_attempts,
            session_id=session_id,
            budget=budget,
            context=context,
            default_session_id=default_agent_session(self),
        )

    async def ask(
        self,
        question: str,
        *,
        knowledge: str | list[str] | tuple[str, ...] | None = None,
        k: int | None = None,
        where: dict[str, Any] | None = None,
        citations: bool = True,
        session_id: str | None = None,
        budget: RunBudget | None = None,
        context: RunContext | None = None,
    ) -> RAGAnswer:
        """Retrieve relevant knowledge before producing a grounded answer.

        Unlike :meth:`invoke`, which lets the model decide whether to use a
        knowledge tool, ``ask`` always retrieves first. The same task,
        cancellation, policy, telemetry, history and infer-loop boundaries are
        retained.

        Args:
            question: User question to answer.
            knowledge: Optional knowledge name or names. Omit to search every
                source attached to this agent.
            k: Optional result count per knowledge source.
            where: Optional metadata filters passed to every selected source.
            citations: Whether to request bracketed citations and return
                citation metadata.
            session_id: Conversation partition. Pass distinct IDs for
                independent conversations when conversation state is enabled.
            budget: Optional run limits overriding the context budget.
            context: Copied run controls. Session defaults to its session or
                ``ask_session_id``; an explicit session_id takes precedence.

        Returns:
            Grounded answer text plus the retrieved hits and citations.

        Raises:
            RuntimeError: Knowledge or an LLM has not been configured.
            ValueError: The question is empty.
            TaskExecutionError: The returned task failed or was canceled.
                Retrieval, handler, provider and policy exceptions propagate
                unchanged.
        """
        if not self.knowledge:
            raise RuntimeError("Agent.ask requires at least one attached knowledge source")
        if self.llm is None and self.llm_factory is None:
            raise RuntimeError("Agent.ask requires an LLM to generate an answer")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question cannot be empty")
        selected = [knowledge] if isinstance(knowledge, str) else list(knowledge or ())
        infer_metadata: dict[str, Any] = {
            "retrieval": "always",
            "citations": citations,
        }
        if selected:
            infer_metadata["knowledge"] = selected
        if k is not None:
            infer_metadata["k"] = k
        if where:
            infer_metadata["where"] = dict(where)

        task = Task.create_infer(prompt=question, metadata=infer_metadata)
        prepare_task(
            task,
            session_id=session_id,
            budget=budget,
            context=context,
            default_session_id=default_agent_session(self, "ask_session_id"),
        )
        request_item_ids = {item.id for item in [*task.messages, *task.artifacts]}
        result_task = await self.run_task(task)
        result_task.raise_for_status()
        content = response_content(result_task, request_item_ids)
        if content is None:
            content = "No response generated"
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
        hits: list[SearchHit] = list(getattr(result_task, "_rag_hits", ()))
        source_citations: list[Citation] = list(getattr(result_task, "_rag_citations", ()))
        return RAGAnswer(
            text=text,
            citations=source_citations if citations else [],
            hits=hits,
            query=question,
        )

    async def discover_agents(self, filter_by: dict[str, Any] | None = None) -> list[AgentCard]:
        """Discover agents in the registry.

        Args:
            filter_by: Optional filter criteria (e.g., {"capabilities.streaming": True})

        Returns:
            List of matching AgentCard objects
        """
        if not self.registry_client:
            return []

        # Simple TTL caching
        cache_key = str(filter_by)
        if self._discovery_ttl > 0:
            cached = self._discovery_cache.get(cache_key)
            if cached:
                timestamp, cards = cached
                if time.time() - timestamp < self._discovery_ttl:
                    return cards

        cards = await self.registry_client.discover(filter_by=filter_by)

        if self._discovery_ttl > 0:
            self._discovery_cache[cache_key] = (time.time(), cards)

        return cards

    async def register(self) -> None:
        """Register this agent in the global registry.

        Raises:
            ValueError: If agent with same URL or name already exists
        """
        if not self.registry_client:
            return
        await self.registry_client.register(self.card)

    async def unregister(self) -> None:
        """Unregister this agent from the global registry."""
        if not self.registry_client:
            return
        await self.registry_client.unregister(self.card.url)


class AgentToolMixin(_AgentMixinBase):
    """Manages tools, skills and runtime action authorization."""

    def add_worker_tool(
        self,
        worker: str,
        *,
        name: str | None = None,
        tool: str | None = None,
        description: str | None = None,
    ) -> WorkerTool:
        """Expose one local worker through a small typed inference tool.

        The worker must already be registered in ``subagents`` under its exact
        name. An inference facade accepts ``task: str``; ``tool=...`` copies the
        selected child's declared arguments and result schema. ``name`` defaults
        to the worker name or ``<worker>_<tool>`` and must not collide with an
        existing/runtime tool. Registration never replaces or executes a tool.

        This is a declaration for model-driven parent inference. The runtime
        turns its tool calls into the existing ``agent_call`` action before
        policy and checkpointing; it does not invoke a child through a Python
        wrapper. Standalone ``call_tool`` calls create a native parent task;
        calls inside another active task must use its native delegation route.

        Returns:
            The registered worker facade. Keep it as configuration metadata;
            use ``parent.invoke`` or ``start_run`` to execute parent inference.
        """
        from protolink.agents.worker_tools import make_worker_tool

        facade = make_worker_tool(self, worker, name=name, tool=tool, description=description)
        self.add_tool(facade)
        return facade

    def add_tools(self, tools: Iterable[BaseTool | Callable[..., Any]]) -> None:
        """Register an iterable of tools or typed functions in order.

        Each item follows add_tool's metadata inference and replacement rules.
        Registration executes no tool. If an item is invalid, earlier items stay
        registered; use explicit Tool objects to configure policy or schemas.
        """
        for tool in tools:
            self.add_tool(tool)

    async def add_mcp(
        self,
        adapter: MCPToolAdapter | None = None,
        *,
        transport: Literal["stdio", "sse", "streamable_http"] | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        url: str | None = None,
        headers: dict[str, str] | None = None,
        include: Sequence[str] | None = None,
        prefix: str = "",
    ) -> list[Tool]:
        """Discover and register MCP tools, returning their native Tool wrappers.

        Pass command/args for stdio, url/headers for legacy SSE, or select
        transport="streamable_http" with a URL. A configured adapter provides
        full control. Requires the optional ``mcp`` extra. Discovery contacts
        the server (and starts its process for stdio) but calls no tool. The
        adapter owns per-request sessions unless inside adapter.session().

        ``include`` selects original server names; ``prefix`` changes only their
        local names. Unknown selections and existing local names raise ValueError
        before registration. Use add_tools for deliberate replacement instead.
        Configuration arguments cannot be combined with a supplied adapter.
        """
        from protolink.tools.adapters import MCPToolAdapter

        if adapter is not None and any(value is not None for value in (transport, command, args, url, headers)):
            raise ValueError("Pass an MCP adapter or connection options, not both")
        if adapter is None:
            if (command is None) == (url is None):
                raise ValueError("Specify exactly one of command or url")
            if transport is not None and (transport == "stdio") != (command is not None):
                raise ValueError("Use command with stdio and url with HTTP transports")
            adapter = MCPToolAdapter(
                transport=transport or ("stdio" if command is not None else "sse"),
                command=command,
                args=args,
                url=url,
                headers=headers,
            )
        tools = await adapter.get_tools_async()
        if include is not None:
            selected = set(include)
            unknown = selected - {tool.name for tool in tools}
            if unknown:
                raise ValueError(f"Unknown MCP tools: {sorted(unknown)}")
            tools = [tool for tool in tools if tool.name in selected]
        from dataclasses import replace

        tools = [replace(tool, name=prefix + tool.name) for tool in tools]
        names = [tool.name for tool in tools]
        if len(set(names)) != len(names) or any(name in self.tools for name in names):
            raise ValueError("MCP tool names conflict; choose a prefix or a smaller selection")
        for tool in tools:
            self.add_tool(tool)
        return tools

    def add_tool(self, tool: BaseTool | Callable[..., Any]) -> None:
        """Register a tool or Python callable and synchronize its advertised skill.

        Plain synchronous and asynchronous callables are wrapped with
        ``Tool.from_callable()`` to infer their name, cleaned docstring and
        schemas. Existing tools are retained unchanged, including custom
        structural tools and MCP wrappers. Registration never calls the tool.

        Args:
            tool: A tool instance or Python callable. For explicit metadata,
                pass ``Tool.from_callable(func, name=..., capabilities=...)``.

        Raises:
            TypeError: The value is not callable or cannot be inspected.
            ValueError: Callable inspection or metadata inference fails, or
                the tool would replace an attached knowledge source's tool.

        Registering an existing name replaces the runtime tool and updates its
        skill. Use ``agent.call_tool()`` or task execution to invoke it through
        argument validation, policy and approval checks.
        """
        if not callable(tool):
            raise TypeError("add_tool expects a tool instance or a Python callable")
        from protolink.agents.worker_tools import WorkerTool

        if isinstance(tool, WorkerTool):
            tool.require_parent(self)
        # Legacy structural tools may omit optional examples and capabilities.
        if not all(hasattr(tool, field) for field in ("name", "description", "input_schema", "output_schema", "tags")):
            tool = Tool.from_callable(tool)
        tool = cast(BaseTool, tool)
        existing_tool = self.tools.get(tool.name)
        if (
            existing_tool is not None
            and existing_tool is not tool
            and getattr(existing_tool, "_protolink_knowledge_tool", False)
        ):
            raise ValueError(f"Tool '{tool.name}' belongs to an attached knowledge source and cannot be replaced")
        replacing_runtime_tool = existing_tool is not None
        self.tools[tool.name] = tool
        skill = AgentSkill(
            id=tool.name,
            description=tool.description or f"Tool: {tool.name}",
            input_schema=tool.input_schema or {},
            output_schema=tool.output_schema or {},
            tags=tool.tags or [],
            examples=getattr(tool, "examples", None) or [],
        )
        for index, existing_skill in enumerate(self.card.skills):
            if existing_skill.id == tool.name:
                if replacing_runtime_tool:
                    self.card.skills[index] = skill
                return
        self._add_skill_to_agent_card(skill)

    def add_knowledge(self, knowledge: Knowledge | Retriever) -> Knowledge:
        """Attach knowledge and register its read-only retrieval tool.

        Plain retrievers are wrapped as a source named ``"knowledge"``. Wrap a
        retriever in :class:`~protolink.rag.Knowledge` when supplying a custom
        name, description, reranker, or result limit.

        Args:
            knowledge: Knowledge façade or structural ``Retriever``.

        Returns:
            The normalized :class:`Knowledge` object.

        Raises:
            ValueError: A knowledge name or generated tool name already exists.
        """
        active = knowledge if isinstance(knowledge, Knowledge) else Knowledge(knowledge)
        if active.name in self.knowledge:
            raise ValueError(f"Knowledge source '{active.name}' is already attached")
        tool = active.as_tool()
        if tool.name in self.tools:
            raise ValueError(
                f"Knowledge tool '{tool.name}' conflicts with an existing tool. Choose a different Knowledge name."
            )
        self.knowledge[active.name] = active
        self.add_tool(tool)
        self.card.capabilities.rag = True
        self.card.capabilities.tool_calling = True
        return active

    def retriever(
        self,
        *,
        name: str = "knowledge",
        description: str | None = None,
        default_k: int = 5,
    ):
        """Decorate a sync or async search function as Agent knowledge."""

        def decorator(function):
            self.add_knowledge(
                Knowledge.from_callable(
                    function,
                    name=name,
                    description=description,
                    default_k=default_k,
                )
            )
            return function

        return decorator

    @overload
    def tool(self, name: ToolCallableT, /) -> ToolCallableT: ...

    @overload
    def tool(
        self,
        name: str | None = None,
        description: str | None = None,
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        examples: list[Any] | None = None,
        capabilities: list[str] | tuple[str, ...] | set[str] | None = None,
        action_builder: ActionBuilder | None = None,
        sync_execution: SyncExecution | None = None,
        *,
        validate_output: bool = False,
        repair_output: Callable[[Any], Any] | None = None,
    ) -> Callable[[ToolCallableT], ToolCallableT]: ...

    def tool(
        self,
        name: str | ToolCallableT | None = None,
        description: str | None = None,
        input_schema: dict[str, Any] | None = None,
        output_schema: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        examples: list[Any] | None = None,
        capabilities: list[str] | tuple[str, ...] | set[str] | None = None,
        action_builder: ActionBuilder | None = None,
        sync_execution: SyncExecution | None = None,
        *,
        validate_output: bool = False,
        repair_output: Callable[[Any], Any] | None = None,
    ) -> ToolCallableT | Callable[[ToolCallableT], ToolCallableT]:
        """Register a function as a tool while preserving the original callable.

        Use ``@agent.tool`` or ``@agent.tool()`` to infer the name, cleaned
        docstring and schemas. Explicit metadata overrides those defaults;
        ``@agent.tool("name", "description")`` remains supported. Functions
        without a docstring use ``"Call <name>."`` as their description.

        Args:
            name: Public tool name, or the function when used without parentheses.
            description: Human-readable purpose; defaults to the function docstring.
            input_schema: Optional JSON Schema for keyword arguments.
            output_schema: Optional JSON Schema for the return value.
            validate_output: Check returned data against the output schema.
            repair_output: Optionally transform an invalid value once, without rerunning the tool.
            tags: Optional discovery and presentation tags.
            examples: Optional usage examples.
            capabilities: Permission capabilities required before execution.
            action_builder: Optional callable that enriches the prepared ``RunAction`` with metadata or preview
                artifacts.
            sync_execution: Override the agent's synchronous tool default with
                ``"thread"`` or ``"inline"``. Async callables always run directly.

        Returns:
            The unchanged function for bare decoration, or a decorator that
            registers and returns it. Calling that function directly remains a
            normal Python call; use ``agent.call_tool()`` for runtime policy.
        """

        def decorator(func: ToolCallableT) -> ToolCallableT:
            self.add_tool(
                Tool.from_callable(
                    func,
                    name=name if isinstance(name, str) else None,
                    description=description,
                    input_schema=input_schema,
                    output_schema=output_schema,
                    tags=tags,
                    examples=examples,
                    capabilities=capabilities,
                    action_builder=action_builder,
                    sync_execution=sync_execution,
                    validate_output=validate_output,
                    repair_output=repair_output,
                )
            )
            return func

        if name is None or isinstance(name, str):
            return decorator
        return decorator(name)

    async def call_tool(self, tool_name: str, **kwargs: Any) -> Any:
        """Validate, authorize and call a registered tool.

        Direct calls use a fresh run context and return the raw tool result.
        Use ``run_task(Task.create_tool_call(...))`` when you also need task
        lifecycle state, cancellation by task ID and durable task snapshots.

        Args:
            tool_name: Registered tool name.
            **kwargs: Keyword arguments validated before policy and approval.

        Returns:
            The tool's return value, including ``None`` or falsey values.

        Raises:
            ValueError: The tool is not registered or its arguments are invalid.
                Tool, policy and approval exceptions propagate unchanged.
        """
        tool = self.tools.get(tool_name, None)
        if not tool:
            raise ValueError(f"Tool {tool_name} not found")
        from protolink.agents.worker_tools import WorkerTool
        from protolink.core.execution import current_task

        if isinstance(tool, WorkerTool):
            if current_task() is not None:
                raise ValueError(
                    "Worker facade call_tool requires a standalone parent task; use native delegation inside a run"
                )
            from protolink.core.durable import RunInterrupted
            from protolink.core.task import TaskState

            task = await self.run_task(Task.create_tool_call(tool_name, kwargs))
            if task.state is TaskState.INPUT_REQUIRED:
                raise RunInterrupted(task)
            task.raise_for_status()
            return task.get_output()

        if self.durability is not None and current_task() is None:
            from protolink.core.durable import RunInterrupted
            from protolink.core.task import TaskState

            task = await self.run_task(Task.create_tool_call(tool_name, kwargs))
            if task.state is TaskState.INPUT_REQUIRED:
                raise RunInterrupted(task)
            task.raise_for_status()
            return task.get_output()

        task = current_task()
        context = RunContext.from_task(task) if task is not None else RunContext(agent_chain=[self.card.name])
        return await self.call_tool_in_context(tool_name, context, **kwargs)

    async def call_tool_in_context(
        self,
        tool_name: str,
        context: RunContext,
        **kwargs: Any,
    ) -> Any:
        """Invoke a registered tool using an explicit run context.

        This variant is intended for application runtimes and deterministic flows that call tools directly while
        preserving per-run permissions, cancellation, trace correlation and approval behavior.

        Args:
            tool_name: Name of the registered tool to invoke.
            context: Active typed runtime context.
            **kwargs: Tool keyword arguments validated before authorization.

        Returns:
            The raw tool result.
        """
        tool = self.tools.get(tool_name)
        if not tool:
            raise ValueError(f"Tool {tool_name} not found")
        from protolink.agents.worker_tools import WorkerTool

        if isinstance(tool, WorkerTool):
            raise ValueError(
                "Worker facades require their native parent task; use standalone call_tool or model-driven delegation"
            )
        from protolink.agents.engine import _current_task_budget
        from protolink.core.budget import BudgetEnforcer, BudgetExceededError
        from protolink.core.execution import ToolExecution, current_task, execute_authorized_tool

        budget = _current_task_budget(None) or getattr(context, "_tool_budget", None) or BudgetEnforcer(context)
        context._tool_budget = budget
        decision = budget.check_next_step()
        if not decision.allowed:
            raise BudgetExceededError(decision)
        authorization, _ = await self._authorize_tool_action(tool, kwargs, context)
        decision = budget.check_tool_call()
        if not decision.allowed:
            raise BudgetExceededError(decision)
        task = current_task()
        token = self.get_cancellation_token(task.id) if task else None
        with sync_execution_scope(self.sync_execution, self._sync_workers):
            return await execute_authorized_tool(tool, ToolExecution(authorization, context, budget, token))

    async def authorize_action(
        self,
        action: RunAction,
        context: RunContext | None = None,
    ) -> ActionAuthorization:
        """Authorize an arbitrary runtime action without executing it.

        This public primitive supports deterministic flows and application runtimes that prepare side effects outside
        the built-in tool dispatcher. Tool execution paths call the same authorizer internally after enriching actions
        with tool-declared capabilities and preview artifacts.

        Args:
            action: Concrete operation to evaluate.
            context: Optional active run context. A fresh context associated with this agent is created when omitted.

        Returns:
            A successful authorization record.

        Raises:
            ActionDeniedError: Policy or an approver denied the operation.
            ApprovalRequiredError: Approval is required but no handler exists.
        """
        active_context = context or RunContext(agent_chain=[self.card.name])
        return await self.action_authorizer.authorize(action, active_context)

    async def _prepare_tool_action(
        self,
        tool: BaseTool,
        arguments: dict[str, Any],
        context: RunContext,
    ) -> tuple[RunAction, dict[str, Any]]:
        """Validate tool arguments and prepare their concrete runtime action."""
        validate_args = getattr(tool, "validate_args", None)
        if getattr(tool, "_protolink_validates_args", False) and callable(validate_args):
            call_args = validate_args(arguments)
        else:
            call_args = validate_tool_args(arguments, getattr(tool, "input_schema", None))

        declared_capabilities = tuple(getattr(tool, "capabilities", None) or ())
        prepare = getattr(tool, "prepare_action", None)
        if callable(prepare):
            prepared = prepare(call_args, context)
            if inspect.isawaitable(prepared):
                prepared = await prepared
            if not isinstance(prepared, RunAction):
                raise TypeError(f"Tool '{tool.name}' prepare_action() must return RunAction")
            action = prepared.with_capabilities(declared_capabilities)
            action = action.with_artifacts(action.artifacts)
        else:
            action = RunAction(
                kind="tool.call",
                name=tool.name,
                payload={"arguments": call_args},
                capabilities=frozenset(declared_capabilities),
                description=tool.description or None,
            )

        prepared_arguments = action.payload.get("arguments", call_args)
        if not isinstance(prepared_arguments, dict):
            raise TypeError(f"Tool action '{action.name}' payload.arguments must be a dictionary")

        if getattr(tool, "_protolink_validates_args", False) and callable(validate_args):
            prepared_arguments = validate_args(prepared_arguments)
        else:
            prepared_arguments = validate_tool_args(prepared_arguments, getattr(tool, "input_schema", None))
        action_payload = dict(action.payload)
        action_payload["arguments"] = prepared_arguments
        return action.with_payload(action_payload), prepared_arguments

    async def _authorize_tool_action(
        self,
        tool: BaseTool,
        arguments: dict[str, Any],
        context: RunContext,
    ) -> tuple[ActionAuthorization, dict[str, Any]]:
        """Prepare and authorize a tool operation immediately before execution."""
        from protolink.core.durable import _json, current_durable_run
        from protolink.storage.durable import CheckpointMismatchError, UncertainExecutionError

        durable = current_durable_run()
        if durable is not None and durable.entry is not None:
            entry = durable.entry
            if entry["state"] in {"executing", "uncertain"}:
                raise UncertainExecutionError(
                    f"Action '{entry['action']['action_id']}' has no committed outcome; reconcile it first"
                )
            if entry["state"] == "succeeded":
                action = RunAction.from_dict(entry["action"])
                if entry.get("tool_name", action.name) != tool.name or entry.get("source_arguments") != _json(
                    arguments
                ):
                    raise CheckpointMismatchError("Saved tool receipt does not match the pending call")
                # The original effect can itself change resource preconditions.
                # Reuse its authorized operation and receipt instead of preparing
                # a new preview against the now-changed external state.
                return await self.authorize_action(action, context), action.payload["arguments"]
        action, call_args = await self._prepare_tool_action(tool, arguments, context)
        if durable is not None:
            action = durable.prepare(action)
            assert durable.entry is not None
            # An action builder may choose a display name different from the registered tool.
            durable.entry["tool_name"] = tool.name
            durable.entry["source_arguments"] = _json(arguments)
            durable.save()
        authorization = await self.authorize_action(action, context)
        return authorization, call_args

    def _resolve_skills(self, skills_mode: Literal["auto", "fixed"]) -> None:
        """Resolve skills parameter based on mode and update agent card.

        Args:
            skills_mode: "auto" to detect and add skills, "fixed" to use only AgentCard skills
        """
        if skills_mode == "auto":
            # Add auto-detected skills to agent card
            auto_skills = self._auto_detect_skills()
            for skill in auto_skills:
                self._add_skill_to_agent_card(skill)

    def _add_skill_to_agent_card(self, skill: AgentSkill) -> None:
        """Add a skill to the agent card, avoiding duplicates.

        Args:
            skill: AgentSkill to add to the card
        """
        # Check if skill with same ID already exists
        existing_ids = {existing_skill.id for existing_skill in self.card.skills}
        if skill.id not in existing_ids:
            self.card.skills.append(skill)

    def _auto_detect_skills(self, *, include_public_methods: bool = False) -> list[AgentSkill]:
        """Automatically detect skills from available tools and methods.

        Args:
            include_public_methods: Whether to automatically detect skills from public methods of the agent. When True,
            scans all public methods (those not starting with '_') and creates AgentSkill objects from them. When False,
            only detects skills from registered tools. Defaults to False to avoid unintended exposure of all public
            methods as skills.

        Returns:
            List of AgentSkill objects detected from the agent
        """
        detected_skills = []
        # TODO(): Get LLM's skills. e.g. reasoning etc.
        # Detect skills from tools
        for tool_name, tool in self.tools.items():
            skill = AgentSkill(
                id=tool_name,
                description=tool.description or f"Tool: {tool_name}",
                tags=tool.tags if tool.tags else [],
                input_schema=tool.input_schema or {},
                output_schema=tool.output_schema or {},
                examples=getattr(tool, "examples", None) or [],
            )
            detected_skills.append(skill)

        # Detect skills from public methods (excluding internal methods)
        if include_public_methods:
            for attr_name in dir(self):
                if not attr_name.startswith("_") and callable(getattr(self, attr_name)):
                    # Skip methods from base class and common methods
                    if attr_name not in ["handle_task", "handle_task_streaming", "add_tool", "tool", "call_tool"]:
                        method = getattr(self, attr_name)
                        description = method.__doc__ or f"Method: {attr_name}"
                        skill = AgentSkill(id=attr_name, description=description.strip())
                        detected_skills.append(skill)

        return detected_skills


class AgentConfigurationMixin(_AgentMixinBase):
    """Owns transport, model, storage, registry, status and chat configuration."""

    _default_inference_support: ClassVar[bool | None] = None

    @property
    def a2a(self) -> bool:
        """Return whether the optional A2A 1.0 HTTP boundary is enabled."""

        return self._a2a_enabled

    @property
    def client(self) -> AgentClient | None:
        """Get the agent's client component.

        Returns:
            AgentClient instance if transport was provided, else None
        """
        return self._client

    @property
    def server(self) -> AgentServer | None:
        """Get the agent's server component.

        Returns:
            AgentServer instance if transport was provided, else None
        """
        return self._server

    @property
    def transport(self) -> Transport | None:
        return self._transport

    @transport.setter
    def transport(self, transport: TransportType | Transport | None) -> None:
        """Set the transport layer for this agent.

        Args:
            transport: Transport instance for communication
        """

        if transport is None:
            raise ValueError("transport must not be None")

        if not isinstance(transport, str | Transport):
            raise ValueError("Invalid transport type")
        candidate_url = self.card.url
        automatic_url = getattr(self, "_automatic_identity_url", None)
        if getattr(self, "_identity_shorthand", False):
            from .identity import validate_identity_transport

            if isinstance(transport, Transport) and candidate_url == automatic_url:
                candidate_url = transport.url
            validate_identity_transport(candidate_url, transport)

        authenticator = getattr(self, "authenticator", None)
        credentials = getattr(self, "credentials", None)

        if isinstance(transport, str):
            transport_kwargs: dict[str, Any] = {
                "url": candidate_url,
                "authenticator": authenticator,
                "credentials": credentials,
            }
            if getattr(self, "_verbosity", 1) == 0:
                transport_kwargs["log_level"] = "critical"
                transport_kwargs["access_log"] = False
            transport = get_transport(
                transport,
                **transport_kwargs,
            )
        elif isinstance(transport, Transport):
            # Inject authenticator and credentials if the transport doesn't have them but the agent does
            if authenticator is not None and getattr(transport, "authenticator", None) is None:
                setattr(transport, "authenticator", authenticator)  # noqa: B010
            if credentials is not None and getattr(transport, "credentials", None) is None:
                setattr(transport, "credentials", credentials)  # noqa: B010
        else:
            raise ValueError("Invalid transport type")

        transport_type = getattr(transport, "transport_type", None)
        if self._a2a_enabled and transport_type != "http":
            raise ValueError("a2a=True requires an HTTP transport (transport='http' or HTTPTransport)")

        if self.card.url == automatic_url:
            self._automatic_identity_url = candidate_url
        self.card.url = candidate_url
        self._transport = transport
        from .engine import AgentExecutionMixin

        # A custom unary handler does not acquire a matching streaming handler
        # merely by selecting a streaming-capable transport.
        unary_only = (
            type(self).handle_task is not AgentExecutionMixin.handle_task
            and type(self).handle_task_streaming is AgentExecutionMixin.handle_task_streaming
        )
        self.card.capabilities.streaming = bool(getattr(transport, "supports_streaming", False)) and not unary_only
        if transport_type:
            self.card.transport = transport_type
        # Initialize Agent-to-Agent Client
        self._client = AgentClient(
            transport=transport,
            a2a=self._a2a_enabled,
        )
        # Exposes AgentProtocol to Server
        self._server = AgentServer(transport=transport, agent=self, a2a=self._a2a_enabled)

        # Update AgentCard security schemes if authenticator is configured
        if authenticator:
            scheme = getattr(authenticator, "security_scheme", None)
            if scheme:
                if self.card.security_schemes is None:
                    self.card.security_schemes = {}
                self.card.security_schemes[scheme.auth_type] = scheme.to_dict()

    @property
    def llm(self) -> LLM | None:
        """Return the request's resolved model, or the configured default model."""
        active = getattr(self, "_active_llm", None)
        binding = active.get() if active is not None else None
        return binding[1] if binding is not None else self._llm

    @llm.setter
    def llm(self, llm: LLM | str | None) -> None:
        """Resolve a model and refresh health metadata and inference support.

        A configured model supports inference even if its connection check fails
        temporarily. Explicit card declarations take precedence; undeclared custom
        task handlers remain unknown rather than being assumed tools-only.
        """
        if isinstance(llm, str):
            from protolink.llms import create_llm

            llm = create_llm(llm)
        # Update LLM capability in card (handles both object and dict formats)
        # A lazy identity may require private request context. Startup cannot
        # probe that model on behalf of a future caller.
        has_llm = bool(llm and (getattr(llm, "_defer_validation", False) or llm.validate_connection()))
        self._llm = llm
        if hasattr(self.card.capabilities, "has_llm"):
            self.card.capabilities.has_llm = has_llm
        elif isinstance(self.card.capabilities, dict):
            self.card.capabilities["has_llm"] = has_llm
        self._refresh_inference_capability()

    def _refresh_inference_capability(self) -> None:
        """Advertise the request contract independently of model availability."""
        from .engine import AgentExecutionMixin

        declared = self._inference_support_override
        if declared is not None:
            support = declared
        elif self._llm is not None or self.llm_factory is not None:
            support = True
        elif self._default_inference_support is not None:
            support = self._default_inference_support
        else:
            custom_handler = any(
                getattr(type(self), name) is not getattr(AgentExecutionMixin, name)
                for name in (
                    "handle_task",
                    "handle_task_streaming",
                    "_execute_task_impl",
                    "_handle_task_streaming_impl",
                )
            )
            support = None if custom_handler else False
        self.card.capabilities.supports_inference = support

    @property
    def telemetry(self) -> Telemetry | None:
        return self._telemetry

    @telemetry.setter
    def telemetry(self, telemetry: Telemetry | None) -> None:
        """Sets the Agent's telemetry instance.

        Args:
            telemetry: Telemetry instance for observability
        """
        self._telemetry = telemetry
        self._telemetry_error_hooks.clear()

    @property
    def storage(self) -> Storage:
        """The agent's storage instance."""
        return self._storage

    @storage.setter
    def storage(self, storage: Storage) -> None:
        """Set the agent's storage instance and update session manager."""
        self._storage = storage
        if hasattr(self, "_state"):
            self._state.storage = storage

    def get_agent_card(self, *, as_json: bool = True) -> AgentCard | dict[str, Any]:
        """Return the agent's identity card.

        Returns:
            AgentCard with agent metadata
        """
        return self.card.to_dict() if as_json else self.card

    def get_status(self, output_format: Literal["html", "json"] = "html") -> str:
        """Return the agent's status as HTML or JSON.

        Args:
            output_format: Format of the returned status information

        Returns:
            String with agent status information in the specified format
        """
        if output_format == "html":
            return to_status_html(agent=self.card, start_time=self.start_time)
        elif output_format == "json":
            return str(self.card.to_dict())
        raise ValueError(f"Unknown format: {output_format}")

    def get_chat(self) -> str:
        """Return the chat UI page as HTML.

        This endpoint is only available if the agent has an LLM configured.
        It renders a self-contained chat interface that communicates with the agent's POST /chat endpoint.

        Returns:
            HTML string with the chat interface
        """

        if self.llm is None and self.llm_factory is None:
            return "<html><body><h1>Chat not available</h1><p>This agent has no LLM configured.</p></body></html>"

        if not self._expose_chat:
            return "<html><body><h1>Chat not available</h1><p>This agent does not expose a chat UI.</p></body></html>"

        llm_info = {
            "provider": getattr(self.llm, "provider", None),
            "model": getattr(self.llm, "model", None),
            "model_type": getattr(self.llm, "model_type", None),
            "model_params": getattr(self.llm, "model_params", {}),
        }
        return to_chat_html(agent=self.card, llm_info=llm_info, start_time=self.start_time)

    async def handle_chat_message(self, data: dict[str, Any]) -> dict[str, str]:
        """Handle an incoming chat message from the chat UI.

        Expects a JSON body with 'message' and optional 'session_id'. Uses the agent's invoke() method under the hood.

        Args:
            data: Dict with 'message' (str) and optional 'session_id' (str)

        Returns:
            Dict with 'response' key containing the agent's reply
        """
        message = data.get("message", "")
        session_id = data.get("session_id", "chat_default")

        if not message:
            return {"error": "Empty message"}
        if self.llm is None and self.llm_factory is None:
            return {"error": "Agent has no LLM configured"}
        if not self._expose_chat:
            return {"error": "Agent does not expose a chat endpoint"}

        try:
            response = await self.invoke(message=message, part_type="infer", session_id=session_id)
            return {"response": response}
        except Exception as e:
            return {"error": str(e)}

    def _build_tools_prompt(
        self,
        tools: dict[str, BaseTool] | None = None,
    ) -> str | None:
        """Return deterministic JSON metadata for tools exposed to the LLM.

        Example:
            [
              {
                "capabilities": ["network.read"],
                "description": "Read weather data.",
                "input_schema": {"type": "object"},
                "name": "get_weather",
                "output_schema": {"type": "object"}
              }
            ]

        Tool names and capability labels are sorted so equivalent tool maps
        produce byte-for-byte identical prompts. ``default=str`` retains
        compatibility with custom tools that still expose legacy Python type
        objects as schema metadata while keeping the emitted document valid
        JSON.
        """
        active_tools = self.tools if tools is None else tools
        if not active_tools:
            return ""

        tool_metadata = []
        for name in sorted(active_tools):
            tool = active_tools[name]
            raw_capabilities = getattr(tool, "capabilities", None) or ()
            if isinstance(raw_capabilities, str):
                raw_capabilities = (raw_capabilities,)
            capability_labels = {str(item) for item in raw_capabilities}
            capabilities = sorted(label for label in capability_labels if label)
            tool_metadata.append(
                {
                    "name": name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                    "output_schema": tool.output_schema,
                    "capabilities": capabilities,
                }
            )
        return json.dumps(tool_metadata, ensure_ascii=False, indent=2, sort_keys=True, default=str)

    def set_registry(
        self, registry: TransportType | Registry | RegistryClient | None, registry_url: str | None = None
    ) -> None:
        """Set the registry client for this agent.

        Args:
            registry: RegistryClient instance for communication
            registry_url: URL of the registry
        """

        if registry:
            if isinstance(registry, Registry):
                self.registry_client = registry.client
            elif isinstance(registry, str):
                if registry_url is None:
                    self._logger.error("registry_url cannot be None")
                    return
                transport = get_transport(registry, url=registry_url)
                self.registry_client = RegistryClient(transport=transport)
            elif isinstance(registry, RegistryClient):
                self.registry_client = registry
            else:
                self.registry_client = None
                self._logger.error("Invalid registry type")
        else:
            self.registry_client = None
            self._logger.error("registry argument cannot be None")

    def __repr__(self) -> str:
        return f"Agent(name='{self.card.name}', url='{self.card.url}')"


class AgentSerializationMixin(_AgentMixinBase):
    """Serializes and reconstructs agent configuration dictionaries and YAML."""

    def _serialize_tool(self, tool: BaseTool) -> dict[str, Any]:
        """Serialize a tool to a dictionary representation."""
        tool_dict = {
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.input_schema,
            "output_schema": tool.output_schema,
            "tags": tool.tags,
            "examples": getattr(tool, "examples", None),
            "capabilities": list(getattr(tool, "capabilities", None) or ()),
        }
        sync_execution = getattr(tool, "sync_execution", None)
        if sync_execution is not None:
            tool_dict["sync_execution"] = sync_execution
        if getattr(tool, "validate_output", False):
            tool_dict["validate_output"] = True
        if getattr(tool, "repair_output", None) is not None:
            tool_dict["repair_output"] = {"reconnect_required": True}
        from protolink.agents.worker_tools import WorkerTool

        if isinstance(tool, WorkerTool):
            return {**tool_dict, "type": "worker", "worker_binding": tool.binding, "reconnect_required": True}
        builtin_id = getattr(tool, "_protolink_builtin_id", None)
        if isinstance(builtin_id, str) and builtin_id:
            tool_dict["type"] = "builtin"
            tool_dict["builtin_id"] = builtin_id
        # Check if it is an MCPToolAdapter
        elif tool.__class__.__name__ == "MCPToolAdapter":
            tool_dict["type"] = "mcp"
            tool_dict["mcp_config"] = {
                "transport": getattr(tool, "transport", "stdio"),
                "command": getattr(tool, "command", None),
                "args": getattr(tool, "args", []),
                "url": getattr(tool, "url", None),
                "headers": getattr(tool, "headers", {}),
            }
        elif isinstance(tool, Tool) and (
            tool.action_builder is not None
            or callable(getattr(tool, "execute_authorized", None))
            or type(tool).prepare_action is not Tool.prepare_action
            or type(tool).__call__ is not Tool.__call__
        ):
            # A prepared tool's func may only describe its signature. Importing
            # it as a standalone function would discard preparation and dispatch.
            tool_dict.update(type="native", reconnect_required=True)
        else:
            tool_dict["type"] = "native"
            if hasattr(tool, "func") and callable(tool.func):
                func = tool.func
                if hasattr(func, "__module__") and hasattr(func, "__name__") and func.__module__ != "builtins":
                    tool_dict["func_path"] = f"{func.__module__}:{func.__name__}"
        return tool_dict

    @classmethod
    def _deserialize_tool(
        cls, tool_dict: dict[str, Any], *, repair_output: Callable[[Any], Any] | None = None
    ) -> BaseTool:
        """Deserialize a tool from a dictionary representation."""
        if tool_dict.get("repair_output") and repair_output is None:
            raise ValueError("Reconnect repair_output using Agent.from_dict(..., output_repairs={name: callback})")
        tool_type = tool_dict.get("type", "native")
        if tool_type == "worker":
            raise ValueError("Reconnect worker facades through Agent.from_dict(..., subagents=[...])")
        if tool_type == "builtin":
            from protolink.tools.builtins import _create_builtin

            builtin_id = tool_dict.get("builtin_id")
            if not isinstance(builtin_id, str) or not builtin_id:
                raise ValueError("Serialized built-in tool must include a non-empty builtin_id")
            tool = _create_builtin(builtin_id)
            serialized_name = tool_dict.get("name")
            if serialized_name not in {None, tool.name}:
                raise ValueError(
                    f"Serialized built-in {builtin_id!r} cannot be restored with tool name {serialized_name!r}"
                )
            return tool
        if tool_type == "mcp":
            try:
                from protolink.tools.adapters.mcp_adapter import MCPToolAdapter
            except ImportError:

                class MCPStubTool(BaseTool):
                    def __init__(self, name, description):
                        self.name = name
                        self.description = description
                        self.input_schema = {}
                        self.output_schema = None
                        self.tags = ["mcp"]
                        self.examples = []
                        self.capabilities = tuple(tool_dict.get("capabilities") or ())

                    async def __call__(self, **kwargs):
                        raise RuntimeError(
                            f"MCP tool '{self.name}' could not be invoked because MCP dependency is not installed."
                        )

                return MCPStubTool(tool_dict["name"], tool_dict.get("description", ""))

            mcp_config = tool_dict.get("mcp_config", {})
            adapter = MCPToolAdapter(
                transport=mcp_config.get("transport", "stdio"),
                command=mcp_config.get("command"),
                args=mcp_config.get("args"),
                url=mcp_config.get("url"),
                headers=mcp_config.get("headers"),
            )
            tool = adapter.wrap_tool(tool_dict["name"])
            tool.capabilities = tuple(tool_dict.get("capabilities") or ())
            return tool
        else:
            func_path = tool_dict.get("func_path")
            func: Callable[..., Any] | None = None
            if func_path:
                try:
                    import importlib

                    module_name, func_name = func_path.split(":")
                    module = importlib.import_module(module_name)
                    resolved = module
                    for part in func_name.split("."):
                        resolved = getattr(resolved, part)
                    if callable(resolved):
                        func = resolved
                    else:
                        raise TypeError(f"Object '{func_path}' is not callable")
                except Exception as e:

                    def make_stub(name, err_msg):
                        async def stub_func(**kwargs):
                            raise RuntimeError(
                                f"Tool '{name}' could not be executed because its function "
                                f"'{func_path}' failed to load: {err_msg}"
                            )

                        return stub_func

                    func = make_stub(tool_dict["name"], str(e))

            if func is None:

                def make_stub(name):
                    async def stub_func(**kwargs):
                        raise RuntimeError(f"Tool '{name}' has no associated python function.")

                    return stub_func

                func = make_stub(tool_dict["name"])

            from protolink.tools.tool import Tool

            return Tool(
                name=tool_dict["name"],
                description=tool_dict.get("description", ""),
                input_schema=tool_dict.get("input_schema"),
                output_schema=tool_dict.get("output_schema"),
                tags=tool_dict.get("tags"),
                examples=tool_dict.get("examples"),
                capabilities=tool_dict.get("capabilities"),
                sync_execution=tool_dict.get("sync_execution"),
                validate_output=tool_dict.get("validate_output", False),
                repair_output=repair_output,
                func=func,
            )

    @staticmethod
    def _serialize_transport(transport: Transport) -> dict[str, Any]:
        """Serialize one transport with its independently owned settings."""
        data: dict[str, Any] = {
            "type": getattr(transport, "transport_type", "http"),
            "url": transport.url,
            "timeout": getattr(transport, "timeout", 360.0),
            "config": transport.config.to_dict(),
        }
        tls = getattr(transport, "tls", None)
        if tls is not None:
            data["tls"] = tls.to_dict()
        if hasattr(transport, "backend"):
            data["backend"] = "fastapi" if "FastAPIBackend" in transport.backend.__class__.__name__ else "starlette"
            if hasattr(transport.backend, "validate_schema"):
                data["validate_schema"] = getattr(transport.backend, "validate_schema", False)
        return data

    @classmethod
    def _deserialize_transport(
        cls,
        data: dict[str, Any],
        *,
        fallback_url: str,
        authenticator: Any = None,
        credentials: str | None = None,
    ) -> Transport:
        """Rebuild one transport without promoting its settings onto Agent."""
        kwargs: dict[str, Any] = {
            "url": data.get("url", fallback_url),
            "timeout": data.get("timeout", 360.0),
        }
        if "backend" in data:
            kwargs["backend"] = data["backend"]
        if "validate_schema" in data:
            kwargs["validate_schema"] = data["validate_schema"]
        if isinstance(data.get("config"), dict):
            kwargs["config"] = TransportConfig.from_dict(data["config"])
        if isinstance(data.get("tls"), dict):
            kwargs["tls"] = TLSConfig.from_dict(data["tls"])
        if authenticator is not None:
            kwargs["authenticator"] = authenticator
        if credentials is not None:
            kwargs["credentials"] = credentials
        return get_transport(data.get("type", "http"), **kwargs)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the agent configuration to a dictionary representation."""
        from dataclasses import asdict

        from protolink.storage.durable import SQLiteDurableStore

        level = getattr(self._logger, "level", 20)
        verbosity = 1
        if level == 30:
            verbosity = 0
        elif level == 10:
            verbosity = 2

        data = {
            "card": self.card.to_dict(),
            "skills": self.skills,
            "verbosity": verbosity,
            "expose_chat": self._expose_chat,
            "discovery_ttl": self._discovery_ttl,
            "override_system_prompt": self.override_system_prompt,
            "system_prompt": self._system_prompt,
            "credentials": self.credentials,
            "a2a": self._a2a_enabled,
        }
        if self.sync_execution != "inline":
            data["sync_execution"] = self.sync_execution
        if self._sync_workers.max_workers != 4:
            data["max_sync_workers"] = self._sync_workers.max_workers
        if self.expose_tool_results:
            data["expose_tool_results"] = True
        # This is application configuration, unlike card.to_dict() discovery
        # metadata. Preserve None so restoring an automatically derived card does
        # not turn its current inference support into a permanent override.
        data["card"]["capabilities"]["supports_inference"] = self._inference_support_override
        if self.subagents:
            data["subagents"] = [{"name": name, "reconnect_required": True} for name in self.subagents]
        # A swarm distinguishes explicit root limits from ordinary Agent defaults,
        # even when this Agent has no private children at serialization time.
        if self._explicit_subagent_limits:
            data["subagent_limits"] = asdict(self.subagent_limits)
        if self.durability is not None:
            if isinstance(self.durability, SQLiteDurableStore):
                data["durability"] = {
                    "type": "sqlite",
                    "path": self.durability.path,
                    "lease_seconds": self.durability.lease_seconds,
                }
            else:
                data["durability"] = {"reconnect_required": True}
        if self.durability is not None or self.execution_version != "1":
            data["execution_version"] = self.execution_version
        if self.yield_after_steps is not None:
            data["yield_after_steps"] = self.yield_after_steps
        if self.context_policy is not None:
            data["context_policy"] = self.context_policy.to_dict()
        if self.hooks:
            data["hooks"] = {"reconnect_required": True}
        if self.llm_factory is not None:
            data["llm_factory"] = {"reconnect_required": True}

        policy = self.action_authorizer.policy
        if type(policy) is CapabilityPolicy:
            policy_data = policy.to_dict()
            if (
                policy_data["rules"]
                or policy_data["default_effect"] != "allow"
                or policy_data["name"] != "capability_policy"
            ):
                data["policy"] = policy_data

        # Transport
        if self._transport:
            data["transport"] = self._serialize_transport(self._transport)

        # Registry
        if self.registry_client:
            data["registry"] = self._serialize_transport(self.registry_client.transport)

        # LLM
        # A factory's active provider is private request state, never agent
        # configuration (even if to_dict is called by a running tool).
        configured_llm = self._llm
        if configured_llm:
            llm_config = {
                "provider": configured_llm.provider,
                "model": configured_llm.model,
                "model_params": configured_llm._model_params,
                "reasoning": configured_llm._reasoning,
            }
            base_url = getattr(configured_llm, "base_url", None)
            if base_url:
                llm_config["base_url"] = base_url
            llm_config.update(connection_config(configured_llm))
            if configured_llm.tool_calling is not None:
                llm_config["tool_calling"] = configured_llm.tool_calling
            llm_config["max_tool_corrections"] = configured_llm.max_tool_corrections
            if hasattr(configured_llm, "_supports_tool_calling"):
                llm_config["supports_tool_calling"] = configured_llm._supports_tool_calling
            data["llm"] = llm_config

        # Authenticator
        if self.authenticator:
            auth_type = self.authenticator.__class__.__name__
            if auth_type == "BearerTokenAuth":
                data["authenticator"] = {
                    "type": "bearer",
                    "secret": getattr(self.authenticator, "secret", ""),
                    "algorithm": getattr(self.authenticator, "algorithm", "HS256"),
                    "issuer": getattr(self.authenticator, "issuer", None),
                    "audience": getattr(self.authenticator, "audience", None),
                    "leeway_seconds": getattr(self.authenticator, "leeway_seconds", 0),
                }
            elif auth_type == "APIKeyAuth":
                data["authenticator"] = {
                    "type": "api_key",
                    "valid_keys": getattr(self.authenticator, "valid_keys", {}),
                }
            elif auth_type == "BasicAuth":
                data["authenticator"] = {
                    "type": "basic",
                    "valid_credentials": getattr(self.authenticator, "valid_credentials", {}),
                }
            elif auth_type == "OAuth2DelegationAuth":
                data["authenticator"] = {
                    "type": "oauth2",
                    "exchange_endpoint": getattr(self.authenticator, "exchange_endpoint", ""),
                    "client_id": getattr(self.authenticator, "client_id", ""),
                    "client_secret": getattr(self.authenticator, "client_secret", ""),
                }

        # Tools
        serializable_tools = [
            tool
            for tool in self.tools.values()
            if not getattr(tool, "_protolink_knowledge_tool", False)
            and not getattr(tool, "_protolink_supervision_tool", False)
        ]
        if serializable_tools:
            data["tools"] = [self._serialize_tool(tool) for tool in serializable_tools]

        if self.knowledge:
            data["knowledge"] = [
                {
                    "name": knowledge.name,
                    "description": knowledge.description,
                    "default_k": knowledge.default_k,
                    "managed": knowledge.managed,
                    "reconnect_required": True,
                }
                for knowledge in self.knowledge.values()
            ]
        if self.knowledge or self.retrieval != "auto":
            data["retrieval"] = self.retrieval

        return data

    @classmethod
    def from_dict(cls: type[AgentSerializationT], data: dict[str, Any], **overrides) -> AgentSerializationT:
        """Reconstruct an Agent instance from a dictionary configuration.

        Args:
            data: The serialized configuration dictionary.
            **overrides: Override specific parameters passed to the Agent constructor.
                First-party ``CapabilityPolicy`` configuration is restored by
                default. An explicit ``policy`` takes precedence; custom policies
                and approval handlers must be passed here. Reconnect prepared
                tools and custom executors with ``tools=[...]``.
        """
        card_data = overrides.get("card", data.get("card"))
        if not card_data:
            raise ValueError("Configuration dictionary must contain 'card' field.")

        # Authenticator
        authenticator = overrides.get("authenticator")
        if authenticator is None:
            auth_config = data.get("authenticator")
            if auth_config:
                t = auth_config.get("type")
                if t == "bearer":
                    from protolink.security.auth import BearerTokenAuth

                    authenticator = BearerTokenAuth(
                        secret=auth_config.get("secret", ""),
                        algorithm=auth_config.get("algorithm", "HS256"),
                        issuer=auth_config.get("issuer"),
                        audience=auth_config.get("audience"),
                        leeway_seconds=auth_config.get("leeway_seconds", 0),
                    )
                elif t == "api_key":
                    from protolink.security.auth import APIKeyAuth

                    authenticator = APIKeyAuth(valid_keys=auth_config.get("valid_keys", {}))
                elif t == "basic":
                    from protolink.security.auth import BasicAuth

                    authenticator = BasicAuth(valid_credentials=auth_config.get("valid_credentials", {}))
                elif t == "oauth2":
                    from protolink.security.auth import OAuth2DelegationAuth

                    authenticator = OAuth2DelegationAuth(
                        exchange_endpoint=auth_config.get("exchange_endpoint", ""),
                        client_id=auth_config.get("client_id", ""),
                        client_secret=auth_config.get("client_secret", ""),
                    )

        # Credentials
        credentials = overrides.get("credentials", data.get("credentials"))

        # Transport
        transport = overrides.get("transport")
        if transport is None:
            transport_config = data.get("transport")
            if transport_config:
                try:
                    transport = cls._deserialize_transport(
                        transport_config,
                        fallback_url=card_data.get("url", ""),
                        authenticator=authenticator,
                        credentials=credentials,
                    )
                except Exception:
                    transport = transport_config.get("type", "http")

        # Registry
        registry = overrides.get("registry")
        registry_url = overrides.get("registry_url")
        if registry is None:
            registry_config = data.get("registry")
            if registry_config:
                registry_url = registry_config.get("url")
                try:
                    registry = RegistryClient(
                        cls._deserialize_transport(
                            registry_config,
                            fallback_url=registry_url or "",
                            authenticator=authenticator,
                            credentials=credentials,
                        )
                    )
                except Exception:
                    registry = registry_config.get("type")

        # LLM
        llm_factory = overrides.get("llm_factory")
        if data.get("llm_factory") and llm_factory is None and overrides.get("llm") is None:
            raise ValueError("Reconnect model factories with from_dict(..., llm_factory=...)")
        llm = overrides.get("llm")
        if llm is None and llm_factory is None:
            llm_config = data.get("llm")
            if llm_config:
                from protolink.llms import create_llm

                provider = llm_config.get("provider")
                if "auth" in llm_config:
                    raise ValueError("Reconnect authenticated models with from_dict(..., llm=...) or llm_factory=...")
                if provider == "router":
                    raise ValueError("Reconnect routing models and selector with from_dict(..., llm=RoutedLLM(...))")
                l_kwargs = {
                    "model": llm_config.get("model"),
                    "model_params": llm_config.get("model_params", {}),
                }
                reasoning = llm_config.get("reasoning", "none")
                if reasoning not in ("none", "low", "medium", "high"):
                    raise ValueError("Serialized LLM reasoning must be none, low, medium, or high")
                base_url = llm_config.get("base_url")
                for option in ("tool_calling", "supports_tool_calling", "max_tool_corrections"):
                    if option in llm_config:
                        l_kwargs[option] = llm_config[option]
                if base_url:
                    l_kwargs["base_url"] = base_url
                llm = create_llm(provider, **l_kwargs)
                # Concrete providers do not accept the base LLM's reasoning
                # constructor argument. Restore runtime configuration separately.
                llm._reasoning = reasoning
                llm.build_system_prompt()

        storage = overrides.get("storage")
        state = overrides.get("state")
        telemetry = overrides.get("telemetry")
        logger = overrides.get("logger")
        if "policy" in overrides:
            policy = overrides["policy"]
        else:
            policy_config = data.get("policy")
            if policy_config is None:
                policy = None
            elif isinstance(policy_config, dict):
                policy = CapabilityPolicy.from_dict(policy_config)
            else:
                raise ValueError("Serialized policy configuration must be a dictionary")
        approval_handler = overrides.get("approval_handler")
        knowledge = overrides.get("knowledge")
        if data.get("knowledge") and knowledge is None:
            raise ValueError(
                "Serialized knowledge contains connection descriptors, not credentials or live clients. "
                "Pass knowledge=... to Agent.from_dict() to reconnect the knowledge sources."
            )
        retrieval_value = overrides.get("retrieval", data.get("retrieval", "auto"))
        if retrieval_value not in {"auto", "always", "required"}:
            raise ValueError("retrieval must be 'auto', 'always', or 'required'")
        retrieval = retrieval_value

        skills_val = overrides.get("skills", data.get("skills"))
        skills: Literal["auto", "fixed"] = skills_val if skills_val in ("auto", "fixed") else "auto"

        verbosity_val = overrides.get("verbosity", data.get("verbosity"))
        verbosity: Literal[0, 1, 2] = verbosity_val if verbosity_val in (0, 1, 2) else 1

        expose_chat_val = overrides.get("expose_chat", data.get("expose_chat"))
        expose_chat: bool = bool(expose_chat_val) if expose_chat_val is not None else True

        a2a_val = overrides.get("a2a", data.get("a2a"))
        a2a: bool = bool(a2a_val) if a2a_val is not None else False

        discovery_ttl_val = overrides.get("discovery_ttl", data.get("discovery_ttl"))
        discovery_ttl: int = int(discovery_ttl_val) if discovery_ttl_val is not None else 0

        override_system_prompt_val = overrides.get("override_system_prompt", data.get("override_system_prompt"))
        override_system_prompt: bool = (
            bool(override_system_prompt_val) if override_system_prompt_val is not None else False
        )

        system_prompt = overrides.get("system_prompt", data.get("system_prompt"))

        from protolink.agents.subagents import SubagentLimits
        from protolink.storage.durable import SQLiteDurableStore

        subagents = overrides.get("subagents")
        descriptors = data.get("subagents") or []
        if descriptors:
            if subagents is None:
                raise ValueError("Reconnect local subagents with from_dict(..., subagents=[...])")
            subagents = list(subagents)
            if [child.card.name for child in subagents] != [item["name"] for item in descriptors]:
                raise ValueError("Reconnected subagent names must match the serialized roster")
        subagent_limits = overrides.get("subagent_limits")
        if subagent_limits is None and data.get("subagent_limits"):
            subagent_limits = SubagentLimits(**data["subagent_limits"])
        durability = overrides.get("durability")
        if "durability" not in overrides and data.get("durability"):
            config = data["durability"]
            if config.get("type") != "sqlite":
                raise ValueError("Reconnect the custom durability store with from_dict(..., durability=store)")
            durability = SQLiteDurableStore(config["path"], lease_seconds=config.get("lease_seconds", 300.0))
        from protolink.llms.context_policy import ContextPolicy

        context_policy = overrides.get("context_policy")
        if "context_policy" not in overrides and data.get("context_policy"):
            context_policy = ContextPolicy(**data["context_policy"])
        if data.get("hooks") and "hooks" not in overrides:
            raise ValueError("Reconnect lifecycle callbacks with from_dict(..., hooks=[...])")

        agent = cls(
            card=card_data,
            transport=transport,
            registry=registry,
            registry_url=registry_url,
            llm=llm,
            system_prompt=system_prompt,
            storage=storage,
            state=state,
            telemetry=telemetry,
            skills=skills,
            logger=logger,
            discovery_ttl=discovery_ttl,
            override_system_prompt=override_system_prompt,
            verbosity=verbosity,
            expose_chat=expose_chat,
            a2a=a2a,
            authenticator=authenticator,
            credentials=credentials,
            policy=policy,
            approval_handler=approval_handler,
            knowledge=knowledge,
            retrieval=retrieval,
            subagents=subagents,
            subagent_limits=subagent_limits,
            durability=durability,
            context_policy=context_policy,
            hooks=overrides.get("hooks"),
            llm_factory=llm_factory,
            execution_version=overrides.get("execution_version", data.get("execution_version", "1")),
            yield_after_steps=overrides.get("yield_after_steps", data.get("yield_after_steps")),
            sync_execution=overrides.get("sync_execution", data.get("sync_execution", "inline")),
            max_sync_workers=overrides.get("max_sync_workers", data.get("max_sync_workers", 4)),
            expose_tool_results=overrides.get("expose_tool_results", data.get("expose_tool_results", False)),
        )
        descriptors = data.get("knowledge") or []
        if descriptors:
            if not isinstance(descriptors, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("name"), str) for item in descriptors
            ):
                raise ValueError("Serialized knowledge descriptors must contain string names")
            expected_names = [str(item["name"]) for item in descriptors]
            restored_names = list(agent.knowledge)
            if restored_names != expected_names:
                raise ValueError(
                    "Reconnected knowledge names must exactly match the serialized descriptors: "
                    f"expected {expected_names}, received {restored_names}"
                )

        tools_data = data.get("tools", [])
        bindings = {tool.name: tool for tool in overrides.get("tools") or () if isinstance(tool, Tool)}
        for tool_dict in tools_data:
            if agent.context_policy is not None and tool_dict.get("name") == "read_context_artifact":
                continue
            if tool_dict.get("type") == "worker":
                binding = tool_dict.get("worker_binding")
                if not isinstance(binding, dict) or binding.get("action") not in {"infer", "tool_call"}:
                    raise ValueError("Serialized worker facade requires a canonical worker_binding")
                if (binding["action"] == "tool_call") != isinstance(binding.get("tool"), str):
                    raise ValueError("Serialized worker facade action/tool binding is inconsistent")
                facade = agent.add_worker_tool(
                    binding.get("agent"),
                    name=tool_dict["name"],
                    tool=binding.get("tool"),
                    description=tool_dict.get("description"),
                )
                if facade.input_schema != tool_dict.get("input_schema") or facade.output_schema != tool_dict.get(
                    "output_schema"
                ):
                    raise ValueError("Reconnected worker facade schema differs from its serialized contract")
                continue
            if tool_dict.get("type") == "native" and tool_dict.get("reconnect_required"):
                name = tool_dict["name"]
                bound = bindings.get(name)
                if bound is None:
                    raise ValueError(f"Reconnect tool {name!r} using Agent.from_dict(..., tools=[...])")
                if agent._serialize_tool(bound) != tool_dict:
                    raise ValueError(f"Reconnected tool {name!r} differs from its serialized contract")
                agent.add_tool(bound)
                continue
            repair = overrides.get("output_repairs", {}).get(tool_dict.get("name"))
            tool = cls._deserialize_tool(tool_dict, repair_output=repair)
            agent.add_tool(tool)

        return agent

    def to_yaml_string(self) -> str:
        """Serialize the agent configuration to a YAML string."""
        yaml = require_yaml()

        return yaml.safe_dump(self.to_dict(), sort_keys=False)

    def to_yaml(self, filepath: str) -> None:
        """Export the agent configuration to a YAML file.

        Args:
            filepath: Absolute or relative path to the YAML file.
        """
        yaml_str = self.to_yaml_string()
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(yaml_str)

    @classmethod
    def from_yaml_string(cls: type[AgentSerializationT], yaml_str: str, **overrides) -> AgentSerializationT:
        """Reconstruct an Agent instance from a YAML string.

        Args:
            yaml_str: The YAML string containing agent configuration.
            **overrides: Override specific parameters passed to the Agent constructor. An explicit ``policy`` takes
                precedence over serialized first-party policy data; custom policies and ``approval_handler`` values are
                runtime-only.
        """
        yaml = require_yaml()

        data = yaml.safe_load(yaml_str)
        if not isinstance(data, dict):
            raise ValueError("Invalid YAML configuration format. Must be a mapping/dictionary.")
        return cls.from_dict(data, **overrides)

    @classmethod
    def from_yaml(cls: type[AgentSerializationT], filepath: str, **overrides) -> AgentSerializationT:
        """Load and reconstruct an Agent instance from a YAML file.

        Args:
            filepath: Path to the YAML file.
            **overrides: Override specific parameters passed to the Agent constructor. An explicit ``policy`` takes
                precedence over serialized first-party policy data; custom policies and ``approval_handler`` values are
                runtime-only.
        """
        with open(filepath, encoding="utf-8") as f:
            yaml_str = f.read()
        return cls.from_yaml_string(yaml_str, **overrides)
