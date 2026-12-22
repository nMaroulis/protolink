"""Public Agent class for the Protolink framework.

The :class:`Agent` type is intentionally kept as the stable public façade. Its constructor owns identity and dependency
wiring; reusable runtime behavior lives in mixins and the task execution engine lives in :mod:`protolink.agents.engine`.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal, cast

from protolink.client import RegistryClient
from protolink.core.cancellation import TaskExecutionRegistry
from protolink.core.hooks import AgentHooks, ModelRequest
from protolink.core.policy import ActionAuthorizer, ApprovalHandlerLike, CapabilityPolicy, Policy
from protolink.core.workers import SyncExecution, SyncWorkerPool
from protolink.discovery.registry import Registry
from protolink.llms.base import LLM
from protolink.llms.context_policy import ContextPolicy
from protolink.logging import BaseLogger, ConsoleLogger
from protolink.models import AgentCard
from protolink.rag import Knowledge, RetrievalMode, Retriever
from protolink.security.auth import Authenticator
from protolink.state import State
from protolink.storage import InMemoryStorage, Storage
from protolink.storage.durable import DurableStore, SQLiteDurableStore
from protolink.telemetry.base import Telemetry
from protolink.tools import BaseTool
from protolink.transport import Transport
from protolink.types import StateMode, TransportType

from .durable import AgentDurableMixin
from .engine import AgentExecutionMixin
from .helpers import _coerce_state_operation_request
from .identity import resolve_identity
from .mixins import (
    AgentCommunicationMixin,
    AgentConfigurationMixin,
    AgentControlPlaneMixin,
    AgentLifecycleMixin,
    AgentSerializationMixin,
    AgentToolMixin,
)
from .subagents import SubagentLimits, supervision_tools
from .sync import SyncAgent

__all__ = ["Agent", "SyncAgent", "_coerce_state_operation_request"]


class Agent(
    AgentLifecycleMixin,
    AgentControlPlaneMixin,
    AgentCommunicationMixin,
    AgentToolMixin,
    AgentDurableMixin,
    AgentExecutionMixin,
    AgentConfigurationMixin,
    AgentSerializationMixin,
):
    """Base class for creating local or distributed ProtoLink agents.

    Users should subclass this and implement the handle_task method only when they need custom orchestration. The
    default implementation executes explicit tool and inference parts, supports streaming, cancellation, persistent
    state, delegation, policy checks, telemetry and serialization.
    """

    def __init__(
        self,
        card: AgentCard | dict[str, Any] | None = None,
        transport: TransportType | Transport | None = None,
        registry: TransportType | Registry | RegistryClient | None = None,
        registry_url: str | None = None,
        llm: LLM | str | None = None,
        system_prompt: str | None = None,
        storage: Storage | None = None,
        state: list[StateMode] | State | None = None,
        telemetry: Telemetry | None = None,
        skills: Literal["auto", "fixed"] = "auto",
        logger: BaseLogger | None = None,
        discovery_ttl: int = 0,
        *,
        name: str | None = None,
        description: str | None = None,
        url: str | None = None,
        tools: Iterable[BaseTool | Callable[..., Any]] | None = None,
        sync_execution: SyncExecution = "inline",
        max_sync_workers: int = 4,
        expose_tool_results: bool = False,
        override_system_prompt: bool = False,
        verbosity: Literal[0, 1, 2] = 1,
        expose_chat: bool = True,
        a2a: bool = False,
        authenticator: Authenticator | None = None,
        credentials: str | None = None,
        policy: Policy | None = None,
        approval_handler: ApprovalHandlerLike | None = None,
        run_store: Any | None = None,
        registry_heartbeat_interval: float | None = None,
        knowledge: Knowledge | Retriever | Sequence[Knowledge | Retriever] | None = None,
        retrieval: RetrievalMode = "auto",
        subagents: Iterable[Agent] | None = None,
        subagent_limits: SubagentLimits | None = None,
        durability: DurableStore | str | Path | None = None,
        yield_after_steps: int | None = None,
        execution_version: str = "1",
        context_policy: ContextPolicy | Literal["auto"] | None = None,
        hooks: Iterable[AgentHooks | Callable[[ModelRequest], Any]] | None = None,
        llm_factory: Callable[[], LLM | str | Awaitable[LLM | str]] | None = None,
    ):
        """Initialize agent with its identity card and transport layer.

        Args:
            card: Explicit AgentCard or dict. Alternatively provide name, description,
                and url; those identity options cannot be combined with a card.
            name: Name for a generated card. Required when card is omitted.
            description: Generated card description; defaults to "Agent <name>".
            url: Advertised URL. Local agents default to runtime://<encoded name>.
                Network transport aliases require a URL with an explicit bind port.
                A configured Transport supplies its own URL when this is omitted.
            tools: Typed functions or tool instances registered through add_tools.
            sync_execution: Default for native synchronous tools: ``"inline"``
                preserves event-loop execution; ``"thread"`` uses bounded workers.
                Override per tool with ``Tool.from_callable(..., sync_execution=...)``
                or ``@agent.tool(sync_execution=...)``. Async tools are awaited.
            max_sync_workers: Maximum concurrent worker calls for this agent,
                shared by synchronous tools, model factories and provider calls.
                Canceled calls retain their slot until the thread exits.
            expose_tool_results: Include completed inference tool results in
                public run events. Exposes actual returns before history hooks
                or context offloading; sanitize data in the tool before returning
                it. Defaults to metadata only for private results.
            transport: Transport instance or transport type string. If a Transport object is provided, it's used
                directly. If a string is provided (e.g., "http", "websocket"), a new Transport instance is created
                with default settings using the agent's card URL. Configure TLS, limits, retries, keepalive and
                protocol-specific behavior on a concrete Transport before passing it to Agent.
            registry: Registry instance, RegistryClient, or transport type string. If a Registry object is provided,
                its RegistryClient is extracted. If a RegistryClient is provided, it's used directly.
                If a string is provided, a new RegistryClient is created with default transport settings using
                registry_url. Pass a configured RegistryClient for advanced registry transport behavior.
            registry_url: URL of registry when using string transport type for registry creation.
            llm: Optional LLM instance, provider alias, or "provider:model" string.
                Strings use create_llm with provider defaults; pass an object for
                custom credentials, model parameters, or server URLs. Inference
                support is derived automatically; custom prompt handlers can declare
                ``card.capabilities.supports_inference=True`` without a model.
            system_prompt: This is used as complementary text in the system prompt, which is responsible for explaining
                the agent logic and role. Agent calling, tool calling and other runtime actions are already predefined,
                so the LLM already has the knowledge needed to interact with its environment.
                If you wish to override the system prompt completely, set override_system_prompt to True.
            storage: Optional Storage instance for agent data persistence. It's also used for State persistence.
            state: Agent state. Choose for which modules state should be persistent.
                - ``None`` (default): Stateless. State is wiped on every task.
                - ``["conversation"]``: Persistent conversation history per session. Conversation Session State is
                preserved across tasks with the same ``session_id``.
                Example: ``state=["conversation"]``
            telemetry: Optional Telemetry instance for agent observability and tracing.
            skills: Skills mode - "auto" to detect from tools, "fixed" to use only card-defined skills.
            logger: Custom logger instance. If not provided, a ConsoleLogger will be used.
            discovery_ttl: Time to live in seconds for caching Agent information discovered from the Registry.
            override_system_prompt: If True, overrides system_prompt completely with the system_prompt provided.
            verbosity: Verbosity level - 0 for silent standard Agent logs, 1 for normal, 2 for verbose (debug mode).
            expose_chat: Whether the Agent will expose a chat endpoint for interaction with a UI.
            a2a: Whether to enable the optional A2A 1.0 HTTP compatibility boundary. Disabled by default so existing
                ProtoLink endpoints and outbound behavior remain unchanged. When enabled, the agent must use HTTP.
            authenticator: Optional Authenticator instance for verifying incoming requests to this agent.
            credentials: Optional credentials string used for authenticating outgoing requests.
            policy: Optional runtime policy evaluated before concrete actions execute. Defaults to a backward-compatible
                ``CapabilityPolicy`` that allows actions unless a tool or ``RunContext`` rule restricts one of their
                declared capabilities.
            approval_handler: Optional synchronous or asynchronous application callback that resolves typed approval
                checkpoints. Protolink owns the safety contract; the application owns the user experience used to obtain
                the decision.
            run_store: Optional persistent task/run store. When provided, the agent records task snapshots after direct,
                server and streaming execution paths.
            registry_heartbeat_interval: Optional seconds between registry heartbeat requests after successful
                registration. Leave ``None`` to disable automatic heartbeats.
            knowledge: One knowledge source, retriever, or sequence of sources.
                Each source becomes a typed ``search_<name>`` tool available to
                the infer loop.
            retrieval: Default retrieval behavior for infer tasks:
                ``"auto"`` lets the model choose the knowledge tool,
                ``"always"`` retrieves before inference and ``"required"``
                additionally fails when retrieval finds no passages.
            subagents: Ordinary local Agents exposed through the existing agent_call
                contract, without a registry/server. Children share root budgets and
                satisfy ancestor policies; their conversations are independent.
            subagent_limits: Optional child count, concurrency, depth and background
                tool controls. Defaults allow eight children, four concurrent, depth one.
            durability: Execution checkpoint store or SQLite file path. Durable runs
                pause for approvals/questions/work handoffs and resume through resume/resume_task.
                They use the default engine and blocking local delegation.
            yield_after_steps: Optional model-turn count per cooperative work slice.
                Requires own or inherited parent durability. A settled slice yields an input-required task
                with a RunHandoff; resume_task explicitly authorizes another slice.
                Shared hard budgets and correction history are never reset.
            execution_version: Application-owned version of tool code/dependencies.
                Change it when stored execution must not continue under new code.
            context_policy: Opt-in "auto" or ContextPolicy for bounded model inputs.
            hooks: AgentHooks objects or before_model functions, in execution order.
            llm_factory: Optional zero-argument sync or async function returning an
                LLM or provider:model string. Resolved lazily once for each task
                that needs inference, without changing the shared ``agent.llm``.
                Read private request settings through ``current_request_context``.
                Mutually exclusive with ``llm``; startup never calls this factory
                or validates its provider connection. Reconnect it explicitly
                when restoring an agent from serialized configuration.
        """

        # Validate shorthand endpoints before provider initialization can perform I/O.
        if yield_after_steps is not None and (
            isinstance(yield_after_steps, bool) or not isinstance(yield_after_steps, int) or yield_after_steps < 1
        ):
            raise ValueError("yield_after_steps must be a positive integer or None")
        self.yield_after_steps = yield_after_steps
        self._identity_shorthand = card is None
        self.card, self._automatic_identity_url = resolve_identity(
            card, name=name, description=description, url=url, transport=transport
        )
        # Keep the declaration separate from the derived discovery value so model
        # replacement and configuration round trips retain automatic detection.
        self._inference_support_override = self.card.capabilities.supports_inference
        if llm_factory is not None and not callable(llm_factory):
            raise TypeError("llm_factory must be callable")
        if llm_factory is not None and llm is not None:
            raise ValueError("Configure either llm or llm_factory, not both")
        self.llm_factory = llm_factory
        self._active_llm: ContextVar[tuple[str | None, LLM] | None] = ContextVar(
            f"protolink_agent_llm_{id(self)}", default=None
        )
        # LLM validation is handled by the @llm.setter property.
        self._llm: LLM | None = None
        self.llm = llm
        # Storage
        self._storage: Storage
        self.storage = storage if storage is not None else InMemoryStorage(namespace=self.card.name)
        # Telemetry
        self._telemetry: Telemetry | None = None
        self._telemetry_error_hooks: set[str] = set()
        self.telemetry = telemetry
        # Tools & skills
        self.tools: dict[str, BaseTool] = {}
        if sync_execution not in {"inline", "thread"}:
            raise ValueError("sync_execution must be 'inline' or 'thread'")
        self.sync_execution = sync_execution
        self._sync_workers = SyncWorkerPool(max_sync_workers)
        self.expose_tool_results = expose_tool_results
        self.skills: Literal["auto", "fixed"] = skills
        if retrieval not in {"auto", "always", "required"}:
            raise ValueError("retrieval must be 'auto', 'always', or 'required'")
        self.retrieval: RetrievalMode = retrieval
        self.knowledge: dict[str, Knowledge] = {}
        # Runtime action authorization
        self.action_authorizer = ActionAuthorizer(
            policy=policy or CapabilityPolicy(),
            approval_handler=approval_handler,
        )
        # Live task control is intentionally separate from serialized Task state.
        self._task_executions = TaskExecutionRegistry()
        self._control_tasks: set[asyncio.Task[Any]] = set()
        self.run_store = run_store
        from protolink.core.hooks import normalize_hooks
        from protolink.llms.context_policy import ContextArtifacts, resolve_context_policy

        self.context_policy = resolve_context_policy(context_policy)
        self.context_artifacts = ContextArtifacts()
        self.hooks = normalize_hooks(hooks)
        if not isinstance(execution_version, str) or not execution_version.strip():
            raise ValueError("execution_version must be nonblank text")
        self.execution_version = execution_version
        if subagent_limits is not None and not isinstance(subagent_limits, SubagentLimits):
            raise TypeError("subagent_limits must be a SubagentLimits instance")
        self._explicit_subagent_limits = subagent_limits is not None
        self.subagent_limits = subagent_limits or SubagentLimits()
        self.subagents: dict[str, Agent] = {}
        self._subagent_runs: dict[str, Any] = {}
        for child in subagents or ():
            if not isinstance(child, Agent):
                raise TypeError("subagents must contain Agent instances")
            child_name = child.card.name
            if child_name.casefold() in {self.card.name.casefold(), *(name.casefold() for name in self.subagents)}:
                raise ValueError("Local subagent names must be unique and different from the parent")
            self.subagents[child_name] = child
        if self.subagents and not self.card.capabilities.delegation:
            raise ValueError("subagents require the delegation capability")
        if durability is not None and self.subagent_limits.background:
            raise ValueError("Durable runs use blocking local delegation; background tools are live-only")
        self.durability = SQLiteDurableStore(durability) if isinstance(durability, (str, Path)) else durability
        if self.durability is not None and not all(
            callable(getattr(self.durability, method, None)) for method in ("get", "acquire", "save", "release")
        ):
            raise TypeError("durability must be a file path or implement DurableStore")
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._registry_heartbeat_interval = registry_heartbeat_interval
        self._registry_heartbeat_task: asyncio.Task[Any] | None = None
        # Logger - Maps verbosity to silent, INFO, DEBUG for default console logger.
        self._logger = (
            ConsoleLogger(name=f"protolink.agents.{self.card.name}", level={0: 50, 1: 20, 2: 10}.get(verbosity, 20))
            if logger is None
            else logger
        )
        # Agent State Persistence
        if isinstance(state, State):
            self._state: State = state
        else:
            if state is None:
                self._logger.debug(f"State not provided, agent {self.card.name} will be stateless.")
                self._state: State = State(storage=self.storage, enabled=[])
            else:
                self._state: State = State(storage=self.storage, enabled=state)
                self._logger.debug(f"Agent {self.card.name} state set to {self._state.to_dict()}")
        # LLM prompt
        self._system_prompt: str | None = system_prompt
        self.override_system_prompt: bool = override_system_prompt
        self._verbosity: Literal[0, 1, 2] = verbosity
        # Store authentication configuration
        self.authenticator: Authenticator | None = authenticator
        self.credentials: str | None = credentials
        # A2A 1.0 compatibility is an explicit opt-in at the HTTP boundary.
        self._a2a_enabled = bool(a2a)
        # Initialize client and server components
        if transport is None:
            self._transport, self._client, self._server = None, None, None
            self._logger.debug(
                "No transport provided, agent will not be able to receive tasks. Set agent.transport property"
                " to a configured Transport with a reachable URL to enable communication."
            )
        else:
            self.transport = transport  # init _transport, _client, _server properties
        # Initialize Registry Client
        if not registry:
            self.registry_client = None
            self._logger.debug(
                "No registry provided, agent will not be able to register to the registry or fetch agents.\n"
                "Call set_registry() to configure."
            )
        else:
            self.set_registry(registry, registry_url)
        # Runtime Lifecycle State
        self._background_task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Resolve and add necessary skills
        if knowledge is not None:
            knowledge_items = cast(
                list[Knowledge | Retriever],
                (
                    list(knowledge)
                    if isinstance(knowledge, Sequence) and not isinstance(knowledge, (str, bytes))
                    else [knowledge]
                ),
            )
            for item in knowledge_items:
                self.add_knowledge(item)
        self._resolve_skills(skills)
        # Uptime
        self.start_time: float | None = None
        # Discovery TTL Cache
        self._discovery_ttl = discovery_ttl
        self._discovery_cache: dict[str, tuple[float, list[AgentCard]]] = {}
        # Expose Chat
        self._expose_chat = expose_chat
        # Sync API
        self.sync = SyncAgent(self)
        if tools is not None:
            self.add_tools(tools)
        if self.context_policy is not None:
            from protolink.llms.context_policy import context_artifact_tool

            if "read_context_artifact" in self.tools:
                raise ValueError("read_context_artifact is reserved when context_policy is configured")
            self.add_tool(context_artifact_tool())
        if self.subagent_limits.background:
            self.add_tools(supervision_tools())
