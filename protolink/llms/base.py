"""LLM Base - Abstract base class for all LLM implementations.

This module provides the `LLM` abstract base class that defines the interface for all language model implementations in
Protolink. Whether using API-based providers (OpenAI, Anthropic, Gemini), server-based solutions (Ollama), or local
models (LLaMA.cpp, MPT), all implementations inherit from this class.

Creating a Custom LLM Wrapper
-----------------------------
To add support for a new LLM provider, create a subclass that implements the required abstract methods:

Required Methods:
    - `call(history: ConversationHistory) -> str`: Single response generation
    - `call_stream(history: ConversationHistory) -> AsyncIterator[str]`: Streaming response

Optional Override:
    - `_inject_tool_call(...)`: Customize how tool results are injected into history.
      Override this if your provider has specific tool-calling protocols (e.g. OpenAI requires tool_call_id correlation)
    - `validate_connection() -> bool`: Verify API connectivity or model availability.

Example: Minimal Custom LLM
    ```python
    from collections.abc import AsyncIterator
    from typing import Any, ClassVar
    from protolink.llms.base import LLM
    from protolink.llms.history import ConversationHistory

    class MyCustomLLM(LLM):
        model_type: ClassVar[str] = "api"
        provider: ClassVar[str] = "my_provider"

        def __init__(self, api_key: str, model: str = "default-model"):
            super().__init__(model=model, model_params={"temperature": 0.7})
            self._client = MyProviderClient(api_key)

        def call(self, history: ConversationHistory) -> str:
            # Convert history to provider's format and call API
            messages = [{"role": m["role"], "content": m["content"]} for m in history.messages]
            response = self._client.complete(model=self.model, messages=messages)
            return response.text

        async def call_stream(self, history: ConversationHistory) -> AsyncIterator[str]:
            messages = [{"role": m["role"], "content": m["content"]} for m in history.messages]
            stream = self._client.complete_stream(model=self.model, messages=messages)
            for chunk in stream:
                yield chunk.text

        def validate_connection(self) -> bool:
            try:
                self._client.ping()
                return True
            except Exception:
                return False

        # Optional: Override if provider has native tool-calling protocol
        def _inject_tool_call(self, *, tool_name: str, tool_args: dict, tool_result: Any):
            # Provider-specific tool result injection
            # Default uses system message; override for native tool protocols
            self.history.add_raw({
                "role": "tool",
                "tool_call_id": "...",
                "content": str(tool_result)
            })
    ```

See Also:
    - `protolink.llms.api.openai_client.OpenAILLM`: Example of native tool-calling override
    - `protolink.llms.api.base.APILLM`: Base class for API-based LLMs
    - `protolink.llms.local.base.LocalLLM`: Base class for local models
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from functools import wraps
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Any, ClassVar, Concatenate, Literal, ParamSpec, TypeVar

if TYPE_CHECKING:
    from protolink.tools import BaseTool

from protolink.core.actions import RunAction
from protolink.core.budget import BudgetDecision, BudgetEnforcer, BudgetExceededError, BudgetPolicy
from protolink.core.cancellation import CancellationToken
from protolink.core.citations import _source_metadata
from protolink.core.execution import closing_stream
from protolink.core.hooks import AgentHooks, FinalResponse, ModelRequest, ToolObservation, apply_hooks
from protolink.core.part import Part
from protolink.core.policy import (
    ActionAuthorization,
    ActionDeniedError,
    ActionPolicyError,
    ApprovalRequiredError,
)
from protolink.core.run_context import RunContext
from protolink.core.swarm_budget import current_swarm_budget
from protolink.core.tool_errors import ToolCorrectionLimitError, ToolOutputError, ToolRejectedError
from protolink.llms.actions import (
    AgentCallAction,
    FinalAction,
    LLMAction,
    LLMActionResult,
    ToolCallAction,
    prompt_action_schema,
)
from protolink.llms.compaction import (
    HistoryCompactionResult,
    HistoryCompactionStrategy,
    HistoryCompactor,
)
from protolink.llms.context import ContextManifest, build_context_manifest
from protolink.llms.context_policy import ContextPolicy
from protolink.llms.delegation import validate_delegation_request
from protolink.llms.errors import InferParseError
from protolink.llms.history import EPHEMERAL_TOOL_OBSERVATION_KEY, ConversationHistory
from protolink.llms.metrics import (
    LLMCallMetrics,
    LLMContextUsage,
    LLMModelProfile,
    build_call_metrics,
    context_usage_from_tokens,
    profile_from_value,
)
from protolink.llms.parsing import (
    ActionParseError,
    format_validation_errors,
    infer_unique_agent_for_tool,
    parse_function_call_shorthand,
    parse_infer_response,
    repair_fallback_action_payload,
)
from protolink.llms.prompts import (
    AGENT_LIST_PROMPT,
    BASE_INSTRUCTIONS,
    BASE_SYSTEM_PROMPT,
    NATIVE_AGENT_LIST_PROMPT,
    NATIVE_BASE_INSTRUCTIONS,
    NATIVE_NO_TOOL_PROMPT,
    NATIVE_SYSTEM_PROMPT,
    NATIVE_SYSTEM_REASONING_MAP,
    NATIVE_TOOL_PROMPT,
    SYSTEM_REASONING_MAP,
    TOOL_CALL_PROMPT,
)
from protolink.llms.serialization import json_history_default
from protolink.tools import BaseTool
from protolink.tools.schema import validate_tool_args
from protolink.tools.tool import _dispatch_tool
from protolink.types import LLMProvider, LLMType, ReasoningLevel
from protolink.utils.logging import get_logger

MAX_INFER_STEPS: int = 10  # safety against infinite loops
_HISTORY_RESULT_FALLBACK_CHARS: int = 2_000
logger = get_logger(__name__)

ToolCallingMode = Literal["auto", "native", "json"]
"""Action acquisition policy; ``None`` preserves an adapter's existing default."""
_P = ParamSpec("_P")
_R = TypeVar("_R")


def _tool_calling_scope(
    method: Callable[Concatenate[LLM, _P], Awaitable[_R]],
) -> Callable[Concatenate[LLM, _P], Coroutine[Any, Any, _R]]:
    """Keep adapter selection and any shared deadline active for the whole inference."""

    @wraps(method)
    async def scoped(self: LLM, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        # Direct LLM.infer calls can share a budget even without an Agent
        # task to enforce the deadline during a provider wait or backoff.
        tracker = current_swarm_budget()
        async with tracker._deadline() if tracker is not None else nullcontext(), self._use_tool_calling():
            return await method(self, *args, **kwargs)

    return scoped


def _action_correction_message(
    error: ValueError,
    *,
    tools: dict[str, BaseTool],
    agent_callback_available: bool,
) -> str:
    """Build concise correction feedback from validation and runtime context.

    The runtime does not constrain a model's action choice in advance. After a failed response, however, it can state
    which outer action was detected, whether that action is dispatchable in the current inference and the canonical
    shapes of the alternatives that are actually available.

    Args:
        error: Parser or action-schema failure from the current model response. ``ActionParseError`` supplies structured
            decoded context; ordinary ``ValueError`` instances retain generic decoding feedback.
        tools: Local tools dispatchable by this inference call.
        agent_callback_available: Whether a validated ``agent_call`` can be routed by the runtime.

    Returns:
        A system-history message containing concise validation detail, the most specific capability explanation
        supported by the failure and only the canonical action forms available for the retry.
    """
    detail = error.feedback if isinstance(error, ActionParseError) else str(error)
    action_type = error.action_type if isinstance(error, ActionParseError) else None
    parsed_data = error.parsed_data if isinstance(error, ActionParseError) else None
    lines = [
        "Your previous response was not a dispatchable ProtoLink action.",
        f"Validation feedback:\n{detail}",
    ]

    if action_type == "agent_call":
        if agent_callback_available:
            delegated_action = parsed_data.get("action") if isinstance(parsed_data, dict) else None
            if delegated_action == "infer":
                lines.append(
                    "An `agent_call` with action `infer` requires a non-empty `agent` and `prompt`; "
                    "it cannot contain `tool` or `args`."
                )
            elif delegated_action == "tool_call":
                lines.append(
                    "An `agent_call` with action `tool_call` requires a non-empty `agent`, "
                    "a `tool` and an `args` object; it cannot contain `prompt`."
                )
            else:
                lines.append("The outer `agent_call.action` must be either `infer` or `tool_call`.")
        else:
            lines.append(
                "The response selected `agent_call`, but no agent delegation route is available "
                "for this inference, so that action cannot be dispatched."
            )
    elif action_type == "tool_call":
        if tools:
            lines.append("A `tool_call` requires an available `tool` name and an `args` object.")
        else:
            lines.append(
                "The response selected `tool_call`, but no local tools are available "
                "for this inference, so that action cannot be dispatched."
            )
    elif action_type == "final":
        lines.append("A `final` action requires non-empty `content`.")
    elif action_type and action_type not in {"final", "tool_call", "agent_call"}:
        lines.append(f"The outer action type `{action_type}` is not recognized.")
    elif action_type is None and isinstance(error, ActionParseError):
        if parsed_data is None:
            lines.append("No valid JSON action object could be decoded.")
        else:
            lines.append("No recognized outer action type could be inferred from the decoded object.")

    lines.extend(
        [
            "Return exactly one JSON object using a currently dispatchable action:",
            '- `final`: {"type":"final","content":"..."}',
        ]
    )
    if tools:
        available_tools = ", ".join(sorted(tools))
        lines.append(
            f'- `tool_call` (available tools: {available_tools}): {{"type":"tool_call","tool":"tool_name","args":{{}}}}'
        )
    if agent_callback_available:
        lines.extend(
            [
                '- delegated inference: {"type":"agent_call","agent":"agent_name","action":"infer","prompt":"..."}',
                "- delegated tool call: "
                '{"type":"agent_call","agent":"agent_name","action":"tool_call",'
                '"tool":"tool_name","args":{}}',
            ]
        )
    return "\n".join(lines)


def _coerce_run_context(value: RunContext | dict[str, Any] | None) -> RunContext:
    """Normalize an optional run context value for direct LLM usage."""
    if isinstance(value, RunContext):
        return value
    if isinstance(value, dict):
        return RunContext.from_dict(value)
    return RunContext()


def _history_safe_result(value: Any, *, snapshot: bool = False) -> Any:
    """Return a provider-history-serializable action result.

    Valid JSON-compatible values retain their structure. Circular containers and unusual application objects fall back
    to a bounded representation so a completed external side effect can always be recorded before the loop reaches its
    next cancellation or budget boundary. ``snapshot`` detaches the serialized
    JSON value for execution evidence before model-history transformations.
    """
    try:
        serialized = json.dumps(value, default=json_history_default)
        return json.loads(serialized) if snapshot else value
    except Exception:
        try:
            representation = repr(value)
        except Exception:
            representation = f"<{type(value).__module__}.{type(value).__qualname__}>"
        if len(representation) > _HISTORY_RESULT_FALLBACK_CHARS:
            omitted = len(representation) - _HISTORY_RESULT_FALLBACK_CHARS
            half = _HISTORY_RESULT_FALLBACK_CHARS // 2
            representation = (
                f"{representation[:half]}\n... [{omitted} characters omitted] ...\n{representation[-half:]}"
            )
        return {
            "serialization_fallback": True,
            "value_type": f"{type(value).__module__}.{type(value).__qualname__}",
            "representation": representation,
        }


class LLM(ABC):
    """
    Abstract base class for all Large Language Model (LLM) implementations.

    This class defines the core interface and shared functionality for any LLM,  whether it is API-based (OpenAI,
    Anthropic, Gemini), server-based (Ollama) or local (LLaMA, MPT, etc.).

    Subclasses are expected to define:

    - `model_type` (ClassVar[LLMType]): Type of the LLM (i.e., "api", "server", "local").
    - `provider` (ClassVar[LLMProvider]): Name of the model provider (e.g., "openai").

    Instance variables:

    - `model` (str): The identifier of the model to use (e.g., "gpt-4o-mini").
    - `_model_params` (dict[str, Any]): Model-specific generation parameters. These vary depending on the provider.
        Examples include:
            - OpenAI: temperature, top_p, stop, max_tokens
            - Anthropic: temperature, top_p, max_tokens
            - Gemini: temperature, top_p, max_output_tokens
    - `history` (ConversationHistory): Tracks conversation messages for multi-turn interactions.
    - `compactor` (HistoryCompactor): Owns provider-neutral history compaction, summary generation and isolated
      request-level compaction calls.
    - `system_prompt` (str): Optional system instructions used as context for the model when generating responses. Uses
      default prompts for agent, tool and llm calling.
    - `_reasoning` (ReasoningLevel): Whether to use chain of thought (CoT) for the model, adds reasoning steps to the
      response.

    Usage:

        Subclasses should implement at least:
        - `call(history: ConversationHistory) -> str`: Blocking single-response generation.
        - `call_stream(history: ConversationHistory) -> AsyncIterator[str]`: Streaming response generation.
        - `validate_connection() -> bool`: Optional, to verify API connectivity or model availability.

    Example:

        class OpenAILLM(APILLM):
            provider = "openai"
            model_type = "api"

            def call(self, history):
                ...
    """

    # Class-level metadata (set by subclasses)
    model_type: ClassVar[LLMType]
    provider: ClassVar[LLMProvider]
    _native_tool_calling_available: ClassVar[bool] = False
    _native_tool_calling_default: ClassVar[bool] = False
    _CAPABILITY_CACHE_SECONDS: ClassVar[float] = 300.0

    def __init__(
        self,
        model: str,
        model_params: dict[str, Any],
        *,
        reasoning: ReasoningLevel = "none",
        tool_calling: ToolCallingMode | None = None,
    ) -> None:
        # ---- Instance state ----
        self.model: str = model
        self._model_params: dict[str, Any] = model_params
        self._reasoning: ReasoningLevel = reasoning
        self._active_tool_calling: ContextVar[Literal["native", "json"] | None] = ContextVar(
            f"protolink_tool_calling_{id(self)}", default=None
        )
        self._tool_calling_capability_cache: tuple[str, float, bool | None] | None = None
        self.tool_calling = tool_calling

        self._history: ConversationHistory = ConversationHistory()
        self._active_history: ContextVar[ConversationHistory | None] = ContextVar(
            f"protolink_llm_history_{id(self)}",
            default=None,
        )
        self.compactor: HistoryCompactor = HistoryCompactor(self)
        self.system_prompt: str = self.build_system_prompt(action_mode="json")
        self.metrics_enabled: bool = True
        self._metrics_profile: LLMModelProfile | None = None
        self._max_parse_failures: int = 3
        self._max_tool_corrections: int = 2
        self.sync = SyncLLM(self)

    def __getstate__(self) -> dict[str, Any]:
        """Return deepcopy/pickle state without the task-local context variable."""
        state = dict(self.__dict__)
        state.pop("_active_history", None)
        state.pop("_active_tool_calling", None)
        state.pop("_tool_calling_capability_cache", None)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore deepcopy/pickle state and recreate runtime-local helpers."""
        self.__dict__.update(state)
        self._active_history = self._new_history_context_var()
        self._active_tool_calling = ContextVar(f"protolink_tool_calling_{id(self)}", default=None)
        self._tool_calling_capability_cache = None
        self.compactor = HistoryCompactor(self)

    def _new_history_context_var(self) -> ContextVar[ConversationHistory | None]:
        """Create the context-local history binding for this LLM instance."""
        return ContextVar(
            f"protolink_llm_history_{id(self)}",
            default=None,
        )

    def _ensure_history_context(self) -> None:
        """Initialize history internals for normal and ``__new__`` construction."""
        if not hasattr(self, "_history"):
            self._history = ConversationHistory()
        if not hasattr(self, "_active_history"):
            self._active_history = self._new_history_context_var()

    @property
    def history(self) -> ConversationHistory:
        """Return the current conversation history for this execution context.

        During an agent run, ProtoLink installs a task-local history with :meth:`use_history`. Provider adapters and
        subclass hooks can keep using ``self.history`` while concurrent tasks receive isolated history objects. Outside
        a run context, this property returns the LLM's default history for direct LLM usage and backward compatibility.
        """
        self._ensure_history_context()
        active_history = self._active_history.get()
        return active_history if active_history is not None else self._history

    @history.setter
    def history(self, value: ConversationHistory) -> None:
        """Set the active or default conversation history.

        If a task-local history is active, assignment updates that context only. Otherwise, assignment updates the LLM's
        default history. This preserves existing direct ``llm.history = ...`` usage while preventing concurrent agent
        runs from sharing mutable conversation state.
        """
        if not isinstance(value, ConversationHistory):
            raise TypeError(f"history must be ConversationHistory, got {type(value).__name__}")
        self._ensure_history_context()
        if self._active_history.get() is None:
            self._history = value
        else:
            self._active_history.set(value)

    @property
    def has_active_history(self) -> bool:
        """Return whether this LLM is currently using task-local history."""
        self._ensure_history_context()
        return self._active_history.get() is not None

    @property
    def max_parse_failures(self) -> int:
        """Maximum consecutive action-parse failures before inference stops.

        This is runtime behavior, not a provider generation parameter. Keeping it outside ``model_params`` prevents
        ProtoLink-only configuration from leaking into OpenAI-, Anthropic-, Ollama-, or compatible-server request
        payloads.
        """
        return getattr(self, "_max_parse_failures", 3)

    @max_parse_failures.setter
    def max_parse_failures(self, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("max_parse_failures must be an integer")
        if value < 1 or value > MAX_INFER_STEPS:
            raise ValueError(f"max_parse_failures must be between 1 and {MAX_INFER_STEPS}")
        self._max_parse_failures = value

    @property
    def max_tool_corrections(self) -> int:
        """Maximum corrective turns for rejected tool requests in one inference.

        Defaults to two. Local and delegated tool validation, unavailable
        delegation targets and explicit ``ToolRejectedError`` share this allowance. Zero stops at the first
        rejection. Successful actions do not reset the counter; all further
        model calls and actual tool invocations also consume existing budgets.
        Durable checkpoints preserve the counter across pauses and restarts.
        This is a runtime setting, never a provider generation parameter.
        """
        return getattr(self, "_max_tool_corrections", 2)

    @max_tool_corrections.setter
    def max_tool_corrections(self, value: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("max_tool_corrections must be an integer")
        if not 0 <= value <= MAX_INFER_STEPS:
            raise ValueError(f"max_tool_corrections must be between 0 and {MAX_INFER_STEPS}")
        self._max_tool_corrections = value

    @contextmanager
    def use_history(self, history: ConversationHistory):
        """Temporarily bind a task-local conversation history.

        The binding is implemented with ``contextvars``, so it is isolated per asyncio task and safely follows awaits.
        This lets one LLM instance serve concurrent agent runs without interleaving their messages.

        Args:
            history: Conversation history to use inside the context.

        Yields:
            The same history object for convenience.
        """
        if not isinstance(history, ConversationHistory):
            raise TypeError(f"history must be ConversationHistory, got {type(history).__name__}")
        self._ensure_history_context()
        token = self._active_history.set(history)
        try:
            yield history
        finally:
            self._active_history.reset(token)

    @property
    def tool_calling(self) -> ToolCallingMode | None:
        """Configured action mode, separate from provider generation options.

        ``auto`` uses cached provider capability evidence, choosing JSON when
        support is unknown. ``native`` and ``json`` are explicit overrides.
        ``None`` retains the adapter's original default and legacy capability
        flag. Changing this setting takes effect on the next inference; an
        active inference retains its selected mode.
        """
        return getattr(self, "_tool_calling_mode", None)

    @tool_calling.setter
    def tool_calling(self, mode: ToolCallingMode | None) -> None:
        if mode is not None and mode not in ("auto", "native", "json"):
            raise ValueError("tool_calling must be 'auto', 'native', 'json', or None")
        if mode == "native" and not self._native_tool_calling_available:
            raise ValueError(f"{type(self).__name__} does not implement native tool calling")
        self._tool_calling_mode = mode

    def discover_tool_calling(self) -> bool | None:
        """Return provider evidence for native tools, without generating text.

        Adapters with a known native API contract return ``True``. Configurable
        servers return ``None`` unless their adapter can obtain model-specific
        metadata. Override this hook to return ``True``, ``False`` or ``None``
        for supported, unsupported or unknown configurations. Discovery must
        never invoke a model or execute an application tool.
        """
        return True if self._native_tool_calling_default else None

    def refresh_capabilities(self) -> None:
        """Invalidate cached discovery for the next automatic selection.

        Call this after updating a server, model or chat template behind the
        same endpoint and model name. Cache entries otherwise expire after five
        minutes and configuration changes automatically select a new entry.
        An active inference keeps its current mode.
        """
        self._tool_calling_capability_cache = None

    def resolve_tool_calling(self) -> Literal["native", "json"]:
        """Resolve the runtime policy once, reusing bounded capability checks.

        Explicit modes do not perform discovery. Unknown or unavailable
        capability metadata selects JSON; generation errors and malformed
        actions never change the selected protocol. Cache keys include the
        provider, endpoint, exact model, parameters and request headers.
        """
        active: ContextVar[Literal["native", "json"] | None] | None = getattr(self, "_active_tool_calling", None)
        selected = active.get() if active is not None else None
        if selected is not None:
            return selected
        mode = self.tool_calling
        if mode in ("native", "json"):
            return mode
        if mode is None:
            enabled = getattr(self, "_supports_tool_calling", self._native_tool_calling_default)
            return "native" if enabled else "json"
        if not self._native_tool_calling_available:
            return "json"
        configuration = {
            "provider": self.provider,
            "endpoint": getattr(self, "base_url", None),
            "model": self.model,
            "parameters": self.model_params,
            "headers": getattr(self, "headers", None),
        }
        key = hashlib.sha256(json.dumps(configuration, sort_keys=True, default=str).encode()).hexdigest()
        cached = getattr(self, "_tool_calling_capability_cache", None)
        now = monotonic()
        if cached is None or cached[0] != key or now >= cached[1]:
            try:
                supported = self.discover_tool_calling()
            except Exception as exc:
                logger.warning(f"Tool capability discovery unavailable; using JSON actions: {type(exc).__name__}")
                supported = None
            self._tool_calling_capability_cache = (key, now + self._CAPABILITY_CACHE_SECONDS, supported)
        else:
            supported = cached[2]
        return "native" if supported is True else "json"

    @contextmanager
    def use_tool_calling(self):
        """Pin one action mode for prompts, requests and durable continuation.

        Explicit policies persist their selected mode in the current durable
        task. Resumption reuses that mode even if metadata is temporarily
        unavailable; the stored history and request protocol remain compatible.
        """
        active: ContextVar[Literal["native", "json"] | None] | None = getattr(self, "_active_tool_calling", None)
        if active is None:
            active = self._active_tool_calling = ContextVar(f"protolink_tool_calling_{id(self)}", default=None)
        from protolink.core.durable import current_durable_run

        durable = current_durable_run() if self.tool_calling is not None else None
        saved = durable.data.get("tool_calling_mode") if durable is not None else None
        if saved is not None and saved not in ("native", "json"):
            raise ValueError("Durable checkpoint has an invalid tool-calling mode")
        selected = saved or active.get() or self.resolve_tool_calling()
        if selected == "native" and self.tool_calling is not None and not self._native_tool_calling_available:
            raise ValueError("Durable checkpoint requires an adapter with native tool calling")
        if durable is not None:
            durable.data["tool_calling_mode"] = selected
        if active.get() == selected:
            yield
            return
        token = active.set(selected)
        try:
            yield
        finally:
            active.reset(token)

    @asynccontextmanager
    async def _use_tool_calling(self):
        """Resolve blocking capability metadata before pinning an async request.

        An active or durable saved mode requires no discovery. Synchronous
        callers retain ``use_tool_calling``; async inference and Agent prompts
        use this scope so metadata requests cannot block the event loop.
        """
        from protolink.core.durable import current_durable_run
        from protolink.core.workers import run_sync

        active: ContextVar[Literal["native", "json"] | None] | None = getattr(self, "_active_tool_calling", None)
        if active is None:
            active = self._active_tool_calling = ContextVar(f"protolink_tool_calling_{id(self)}", default=None)
        durable = current_durable_run() if self.tool_calling is not None else None
        saved = durable.data.get("tool_calling_mode") if durable is not None else None
        token = None
        if (
            self.tool_calling == "auto"
            and self._native_tool_calling_available
            and saved is None
            and active.get() is None
        ):
            token = active.set(await run_sync(self.resolve_tool_calling))
        try:
            with self.use_tool_calling():
                yield
        finally:
            if token is not None:
                active.reset(token)

    def configure_metrics(
        self,
        profile: LLMModelProfile | dict[str, Any] | None = None,
        *,
        context_window: int | None = None,
        input_cost_per_million: float | None = None,
        output_cost_per_million: float | None = None,
        currency: str = "USD",
        enabled: bool = True,
    ) -> LLM:
        """Configure optional LLM budget metrics for this model.

        With an explicit ``SwarmBudget(max_cost=...)``, the runtime uses these prices
        to check each attempt, even if metric events are disabled. Otherwise prices
        are observational. When an ``event_callback`` or telemetry backend is attached, Protolink emits
        per-call latency, usage, context-pressure and cost events. Provider token usage is preferred when available;
        otherwise Protolink uses local estimates.

        Args:
            profile: Optional ``LLMModelProfile`` or dictionary. Pass this when you already have model budget metadata.
            context_window: Total context-window size in tokens. Used to compute ``context.used_percent``.
            input_cost_per_million: Input-token price per one million tokens.
            output_cost_per_million: Output-token price per one million tokens.
            currency: Currency code for cost estimates. Defaults to ``"USD"``.
            enabled: Whether to emit metrics when an observer is attached.

        Returns:
            The LLM instance, so callers can configure fluently.
        """
        self.metrics_enabled = enabled
        if profile is not None:
            self._metrics_profile = profile_from_value(profile, provider=self.provider, model=self.model)
            return self

        if context_window is None and input_cost_per_million is None and output_cost_per_million is None:
            return self

        self._metrics_profile = LLMModelProfile(
            context_window=context_window,
            input_cost_per_million=input_cost_per_million,
            output_cost_per_million=output_cost_per_million,
            currency=currency,
            provider=self.provider,
            model=self.model,
        )
        return self

    @property
    def metrics_profile(self) -> LLMModelProfile | None:
        """Return the optional model profile used for context/cost metrics."""
        return self._metrics_profile

    def _attempt_profile(self) -> LLMModelProfile | None:
        """Resolve the selected adapter's profile after routing each model attempt."""
        return self.metrics_profile

    def compact_history(
        self,
        strategy: HistoryCompactionStrategy = "recent",
        *,
        max_messages: int = 20,
        max_tokens: int = 4_000,
        preserve_recent: int = 6,
        summary_max_tokens: int = 512,
    ) -> HistoryCompactionResult:
        """Compact live history through this LLM's ``HistoryCompactor``.

        This convenience facade preserves the direct LLM API. Applications that need the component itself can call
        ``llm.compactor.compact()``.

        Args:
            strategy: ``"recent"``, ``"tokens"``, or ``"summary"``.
            max_messages: Retained-message limit for ``"recent"``.
            max_tokens: Estimated token ceiling for ``"tokens"``.
            preserve_recent: Newest messages protected by smart strategies.
            summary_max_tokens: Requested maximum summary length.

        Returns:
            Structured before/after message and estimated-token counts.
        """
        return self.compactor.compact(
            strategy=strategy,
            max_messages=max_messages,
            max_tokens=max_tokens,
            preserve_recent=preserve_recent,
            summary_max_tokens=summary_max_tokens,
        )

    # ----------------------------------------------------------------------
    # LLM calling (invocation)
    # ----------------------------------------------------------------------

    @abstractmethod
    def call(self, history: ConversationHistory) -> str:
        """Generate a response from the LLM.

        This is the core method that subclasses must implement to call their specific LLM (OpenAI, Anthropic, etc.).

        Args:
            history: Conversation history containing system, user, assistant and tool messages

        Returns:
            str: Raw text response from the LLM
        """
        raise NotImplementedError

    @abstractmethod
    def call_stream(self, history: ConversationHistory) -> AsyncIterator[str]:
        """Generate a streaming response from the LLM.

        This method is defined as a standard function (non-async) that returns an AsyncIterator to ensure strict
        adherence to the Liskov Substitution Principle. Subclasses should implement this as an 'async def' generator
        using 'yield'.

        Note on Implementation:
            In Python, calling an 'async def' function that contains 'yield' returns an AsyncIterator immediately and
            synchronously. Defining this as 'def' in the base class allows subclasses to be used interchangeably
            without requiring an inconsistent 'await' on the initial call, maintaining type-system integrity.

        Implementations must keep blocking network reads and model evaluation off
        the event loop and release their stream on exhaustion, cancellation or
        explicit closure. Consumers that stop early should close the iterator
        (for example, with ``contextlib.aclosing``).

        Args:
            history: Conversation history containing system, user, assistant and tool messages

        Returns:
            AsyncIterator[str]: Incremental text, which may be JSON action fragments.
        """
        raise NotImplementedError

    def chat(self, user_query: str, *, streaming: bool = False) -> str | AsyncIterator[str]:
        """
        High-level convenience method for standard chat usage.

        Args:
            user_query: The user's query/message
            streaming: If True, returns an iterator of response chunks

        Returns:
            str: Complete response if streaming=False
            AsyncIterator[str]: Iterator of response chunks if streaming=True
        """
        self.history.add_user(user_query)
        if streaming:
            return self.call_stream(self.history)
        return self.call(self.history)

    @property
    def uses_native_action_prompt(self) -> bool:
        """Whether this LLM should receive provider-native tool instructions.

        The default is ``False`` because the portable Protolink protocol is a simple JSON action contract. Providers
        that actually send native tool declarations override this so the system prompt does not ask the model to emit
        JSON while the provider API is asking it to call tools.
        """
        return self.resolve_tool_calling() == "native"

    @property
    def supports_native_action_stream(self) -> bool:
        """Whether ``streaming=True`` can acquire actions from native events.

        Providers that override ``call_action_stream()`` to consume structured streaming tool-call events should return
        ``True`` here. Providers that stream plain text should keep the default ``False`` so the agent builds the JSON
        action prompt for streaming inference.
        """
        return self.resolve_tool_calling() == "native"

    def call_action(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
    ) -> LLMActionResult:
        """Return one validated runtime action for the current conversation.

        Subclasses with native tool/function-calling support should override this method and normalize provider-native
        results into :class:`~protolink.llms.actions.LLMActionResult`. The base implementation is the compatibility
        path: call the model for text, parse the prompt-defined JSON action, validate it with Pydantic and return the
        same typed result shape as native adapters.

        Args:
            history: Conversation history for this inference step.
            tools: Local tools available to this agent. Fallback adapters rely on the system prompt for tool
                descriptions; native adapters use this mapping to build provider tool declarations.
            agent_callback_available: Whether agent delegation can be dispatched by the runtime for this step.
            agent_cards: Optional discovered agent cards. The fallback parser uses this context only to repair
                unambiguous legacy shorthand such as ``{"type":"agent_call","prompt":"list_directory(path='.')"}`
                into a fully typed ``AgentCallAction``.

        Returns:
            A normalized and validated action result. The runtime dispatches only this object, never raw provider
                payloads.
        """
        _ = agent_callback_available
        raw_response = self.call(history)
        action = self._parse_infer_response(raw_response, tools=tools, agent_cards=agent_cards)
        return LLMActionResult(action=action, raw_response=raw_response, native=False)

    async def call_action_stream(
        self,
        history: ConversationHistory,
        *,
        tools: dict[str, BaseTool],
        agent_callback_available: bool = False,
        agent_cards: list[Any] | None = None,
        chunk_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMActionResult:
        """Return one action from a streaming model call.

        The base implementation is intentionally simple and local-model friendly: stream text chunks, emit them to the
        optional callback, join the chunks and parse the final text as one Protolink JSON action. API providers with
        native streaming tool-call events override this method and normalize those events into the same
        ``LLMActionResult`` contract. ``chunk_callback`` is awaited for every text
        chunk before reading the next one. It runs on the caller's event loop;
        callback failure or cancellation closes the underlying stream. Chunks
        may contain incomplete JSON and must not be dispatched as actions.
        ``infer()`` emits ``llm_final`` only after a final action is assembled.
        """
        _ = agent_callback_available
        chunks: list[str] = []
        async with closing_stream(self.call_stream(history)) as stream:
            async for chunk in stream:
                chunks.append(chunk)
                if chunk_callback is not None:
                    await chunk_callback(chunk)
        raw_response = "".join(chunks)
        action = self._parse_infer_response(raw_response, tools=tools, agent_cards=agent_cards)
        return LLMActionResult(action=action, raw_response=raw_response, native=False)

    # ----------------------------------------------------------------------
    # Agent-LLM Interface - A2A Operations
    #
    # This is the interface that the Agent class will use to interact with the LLM. It is a controlled, multi-step
    # inference loop that allows the LLM to invoke tools, delegate tasks to other Agents and finally produce an
    # ``infer_output`` Part.
    #
    # LLMs know how to produce these outputs for these actions (tool_calling, delegate_task, final_output) using
    # Protolink's predefined prompts.
    #
    # What's interesting is how Protolink handles tool_calling and how this tool call is appended to the message
    # history. Each class implements its own way of handling tool_calling in order to comply with the LLM's API and
    # internal logic. This implementation should be implemented in `_inject_tool_call`
    # ----------------------------------------------------------------------

    @_tool_calling_scope
    async def infer(
        self,
        *,
        query: str,
        tools: dict[str, BaseTool],
        agent_callback: Callable[[str, str, dict[str, Any]], Awaitable[Any]] | None = None,
        agent_cards: list[Any] | None = None,
        streaming: bool = False,
        event_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        event_metrics: bool | None = None,
        expose_tool_results: bool = False,
        action_authorizer: Callable[[RunAction], Awaitable[ActionAuthorization]] | None = None,
        cancellation_token: CancellationToken | None = None,
        run_context: RunContext | dict[str, Any] | None = None,
        budget_policy: BudgetPolicy | None = None,
        budget_enforcer: BudgetEnforcer | None = None,
        context_policy: ContextPolicy | None = None,
        hooks: tuple[AgentHooks, ...] = (),
        tool_prompt_builder: Callable[[dict[str, BaseTool]], None] | None = None,
        yield_after_steps: int | None = None,
    ) -> Part:
        """
        Execute a controlled, multi-step inference loop against the configured LLM.

        This method implements a deterministic agent runtime over a stateless language model. The LLM is invoked
        iteratively to *declare intent only* using a strict typed action protocol. All side effects (tool execution,
        agent dispatch) are performed by the runtime, never by the LLM itself.

        Workflow Overview
        -----------------
        The inference loop follows a ReAct-style (Reasoning + Acting) pattern:

        1. **Query Injection**: The user query is added to the conversation history.

        2. **LLM Invocation**: The provider adapter returns one normalized ``LLMActionResult``. Native-capable adapters
           use provider tool/function calling and convert returned tool calls into Protolink actions. Fallback adapters
           call the model for JSON text and parse that JSON into the same action models. Raw client API calls are
           wrapped in a transient error handler with exponential backoff and random jitter.

        3. **Action Validation**: The action is validated against the type-safe ``LLMAction`` union. If validation
           fails, recursive field-level diagnostics are extracted from the Pydantic error. The retry message combines
           that concise feedback with any decoded outer action type and the tools or delegation route available to the
           current inference; the parsed-payload preview remains in bounded diagnostics rather than correction history.

        4. **Action Dispatch**: Based on the validated action type:

           - ``final``: The loop terminates and returns the response content.
           - ``tool_call``: The specified tool is executed and its result is injected back into the conversation
             history for the LLM to observe. Unknown tools, schema mismatches and explicit side-effect-free
             ``ToolRejectedError`` rejections return correction feedback within ``max_tool_corrections``.
             Ordinary exceptions inside a tool remain execution failures.
           - ``agent_call``: The request is delegated to another agent via the callback and the result is similarly
             injected into history.

        5. **Iteration**: Steps 2-4 repeat until the LLM produces a ``final`` action or safety limits are exceeded.

        This design ensures the LLM remains stateless and purely declarative. The runtime maintains full control over
        execution, enabling observability, rate limiting and consistent error handling across providers.

        Execution Model
        ---------------
        The LLM operates in a "thought → action → observation" cycle:

        - **Thought**: The LLM reasons about the task (internal, not exposed).
        - **Action**: The LLM outputs a JSON action declaring what it wants to do.
        - **Observation**: The runtime executes the action and injects the result as a new message, which the LLM
          observes on the next iteration.

        This continues until the LLM determines it has enough information to produce a final response to the user.

        Parameters
        ----------
        query : str
            The user-provided task or instruction to be processed by the agent.
        tools : dict[str, BaseTool]
            A mapping of tool names to executable tool instances available for invocation.
            Each tool must be callable with keyword arguments matching its schema.
        agent_callback : Callable[[str, str, dict[str, Any]], Awaitable[Any]], optional
            Async callback for handling ``agent_call`` actions. Signature::

                async def callback(agent_name: str, action_type: str, payload: dict) -> Any

            The callback receives the target agent's name, the action type (``tool_call`` or ``infer``) and the full
            payload. It should return the result from the delegated agent. If None, agent_call actions trigger
            bounded self-correction guidance. ``ToolRejectedError`` may report a guaranteed no-change rejection.
            Ordinary callback exceptions, including ``ValueError``, are execution failures and are not retried.
        agent_cards : list[Any], optional
            Discovered agent cards available for delegation. Provider-native adapters can use these to expose agent
            delegation tools; prompt-fallback parsing uses them to repair unambiguous legacy shorthand emitted by
            smaller local models. Before dispatch the runtime checks exact target/skill identifiers and advertised
            tool argument schemas. Omission preserves custom callback integrations without an authoritative catalog.
        streaming : bool, default False
            Whether to invoke the underlying LLM in streaming mode. When True, the response is collected from an async
            generator before parsing.
        yield_after_steps : int, optional
            Yield a settled checkpoint after this many logical steps in the current
            slice. Requires checkpointed Agent execution. Explicit resume preserves
            the full history, correction counters and shared budget. The run's
            max_steps bounds total execution; without it the existing ten-step
            ceiling still applies across all slices. No extra summary call runs.
        event_callback : Callable[[dict[str, Any]], Awaitable[None]], optional
            Async observer called with normalized inference events. Events include LLM chunks, parsed actions, tool
            execution results, delegated agent calls, final output and recoverable errors. The callback is for
            observability only; the inference loop still returns a final ``Part``.
        event_metrics : bool, optional
            Whether an attached event callback should activate optional call metrics. The default preserves
            direct-caller behavior. Agent sets this to false when its callback exists only for internal action
            receipts, avoiding token-estimation overhead on unobserved runs.
            Call metrics prefer provider token counts and estimate only missing fields.
        expose_tool_results : bool, optional
            Emit a detached JSON-compatible snapshot of the tool's actual return
            in ``tool_result`` events, before hooks or context offloading change
            the model's observation. Agent supplies its explicit public-result
            setting. Defaults to the existing model-history observation; direct
            LLM event callbacks remain responsible for protecting private data.
        action_authorizer : Callable[[RunAction], Awaitable[ActionAuthorization]], optional
            Runtime callback invoked after a model action has been validated but before a tool or delegated agent
            operation executes. The callback may enrich the action, enforce capability policy and obtain an
            application-owned approval decision. Direct LLM usage may omit it; the ``Agent`` runtime supplies its
            configured authorizer.
        cancellation_token : CancellationToken, optional
            Live process-local token checked before model calls and action dispatch. The owning Agent also cancels this
            coroutine directly so awaited provider, tool and delegation operations stop promptly.
        run_context : RunContext | dict, optional
            Active run context used to correlate context manifests and enforce ``RunBudget`` limits during the inference
            loop.
        budget_policy : BudgetPolicy, optional
            Policy used by the built-in ``BudgetEnforcer``. Omit this to use the default allow/warn/deny policy.
        budget_enforcer : BudgetEnforcer, optional
            Existing task-scoped enforcer. The Agent runtime supplies one when several infer/tool parts share a task so
            usage, warnings and runtime accounting remain cumulative. Direct LLM callers may omit it.
        context_policy : ContextPolicy, optional
            Deterministic preparation before requests and bounded observation offloading.
            Agent supplies the scoped artifact inventory/retrieval tool; direct callers
            must supply that scope if their observations require offloading.
        hooks : tuple[AgentHooks, ...], optional
            Ordered authoritative callbacks for model inputs, successful observations
            and final content. Callbacks mutate their input and return None.
        tool_prompt_builder : Callable, optional
            Agent-owned callback that regenerates the system prompt for a filtered
            roster. A hook's explicit compiled-system-message edit takes precedence.

        Returns
        -------
        Part
            A Part instance of type ``infer_output`` containing the final user-facing response produced by the agent.

        Raises
        ------
        InferParseError
            Raised when the configured number of consecutive model responses
            cannot be decoded or validated as ProtoLink actions. The exception
            preserves the final raw model response and parser cause.
        RuntimeError
            Raised in the following scenarios:

            - **LLM call failure**: Network error, API error, or provider-specific issue that persists after retries.
            - **Unrecoverable execution error**: A tool or delegation callback raises an ordinary exception,
              including ``TypeError`` or ``ValueError``. Only explicit no-change rejections are recoverable.
            - **Step limit exceeded**: ``MAX_INFER_STEPS`` reached without ``final``.

        Notes
        -----
        **Action Protocol**

        The runtime dispatches only validated ``LLMAction`` instances. Provider-native adapters expose Protolink tools
        as native functions/tools, then normalize returned provider calls into ``ToolCallAction`` or
        ``AgentCallAction``. Providers without reliable native tool support use the prompt JSON fallback, which must
        return a JSON object containing a ``type`` field matching the discriminated ``LLMAction`` union.

        Supported actions:

        - ``final``: Produce the final response. Requires ``content`` field.
        - ``tool_call``: Execute a local tool. Requires ``tool`` and ``args`` fields.
        - ``agent_call``: Delegate to another agent. Requires ``agent``, ``action`` and action-specific fields
          (``tool``/``args`` or ``prompt``).

        Example valid responses::

            {"type": "final", "content": "The weather in Athens is sunny, 28°C."}

            {"type": "tool_call", "tool": "get_weather", "args": {"location": "Athens"}}

            {"type": "agent_call", "action": "tool_call", "agent": "weather_agent",
             "tool": "get_weather", "args": {"location": "Athens"}}

        **Safety Guardrails**

        1. *Deduplication Detection*: Tracks recent actions in a sliding window of 5. If the LLM produces an identical
           action (same signature), the runtime injects corrective guidance rather than re-executing, preventing
           infinite loops.

        2. *Transient Error Resiliency*: API requests are protected by an exponential backoff handler with random
           jitter. It retries on rate limits (429), server overloads (529), 5xx response codes, timeouts and network
           disconnects.

        3. *Granular Field-Level Self-Correction*: When Pydantic validation fails, the model receives field locations,
           messages and error types plus capability-aware guidance derived from the decoded outer action. Parsed
           payload previews remain in bounded diagnostics instead of being copied into privileged correction history.

        4. *Parse Failure Circuit Breaker*: After the configured number of consecutive JSON parse or schema validation
           failures, raises ``InferParseError`` early rather than consuming the full step budget. Each failure injects
           corrective feedback.

        5. *Bounded Execution*: ``MAX_INFER_STEPS`` (default: 10) prevents runaway execution. Cooperative slices may
           use an explicit ``RunBudget.max_steps`` as the total ceiling instead; all slices share that hard budget.
           Without a cooperative setting, exceeding ten steps raises ``RuntimeError``.

        See Also
        --------
        _inject_tool_call : Provider-specific hook for tool result injection.
        _inject_agent_call : Hook for agent delegation result injection.
        _compute_action_signature : Computes action fingerprints for deduplication.
        _call_with_retry : Wrapped executor for LLM API calls with backoff.
        _parse_infer_response : Validator for LLM responses using Pydantic action models.
        build_system_prompt : Constructs the system prompt with tools and agents.
        """

        active_context = _coerce_run_context(run_context)
        registered_tools = dict(tools)
        if active_context.canceled:
            raise asyncio.CancelledError(active_context.cancel_reason or "Run context was canceled before inference")
        if cancellation_token is not None:
            cancellation_token.raise_if_cancelled()

        from protolink.core.durable import current_durable_run
        from protolink.storage.durable import DurableExecutionError

        durable = current_durable_run()
        if yield_after_steps is not None:
            if isinstance(yield_after_steps, bool) or not isinstance(yield_after_steps, int) or yield_after_steps < 1:
                raise ValueError("yield_after_steps must be a positive integer or None")
            if durable is None:
                raise DurableExecutionError("Cooperative inference handoffs require checkpointed Agent execution")
        saved_loop = durable.loop_state() if durable is not None else None
        active_budget_enforcer = budget_enforcer or BudgetEnforcer(active_context, policy=budget_policy)
        aggregate = current_swarm_budget()
        if saved_loop is not None:
            self.history.replace(saved_loop["history"])
        else:
            self.history.add_user(query)

        steps: int = saved_loop["steps"] if saved_loop is not None else 0
        slice_start = steps
        step_limit = (
            active_context.budget.max_steps
            if yield_after_steps is not None and active_context.budget.max_steps is not None
            else MAX_INFER_STEPS
        )
        parse_failures: int = saved_loop["parse_failures"] if saved_loop is not None else 0
        tool_corrections: int = saved_loop.get("tool_corrections", 0) if saved_loop is not None else 0
        max_tool_corrections = self.max_tool_corrections
        max_parse_failures = self.max_parse_failures
        recent_actions: list[str] = list(saved_loop["recent_actions"]) if saved_loop is not None else []
        max_recent_actions: int = 5  # Window for detecting repeated actions
        observer_disabled = False

        async def emit(event: dict[str, Any]) -> None:
            nonlocal observer_disabled
            if event_callback is not None and not observer_disabled:
                try:
                    await event_callback(event)
                except Exception as exc:
                    # Event observers are explicitly non-authoritative. A broken
                    # telemetry/export callback must not invalidate an already
                    # completed model or tool operation.
                    logger.warning(f"Inference event callback failed; continuing without interrupting the run: {exc}")
                    observer_disabled = True

        def remember_action(signature: str) -> None:
            """Remember only actions that completed successfully."""
            recent_actions.append(signature)
            if len(recent_actions) > max_recent_actions:
                recent_actions.pop(0)

        async def emit_budget_decision(decision: BudgetDecision) -> None:
            if decision.effect == "warn":
                await emit({"type": "budget_warning", "decision": decision.to_dict()})
            elif not decision.allowed:
                await emit({"type": "budget_exceeded", "decision": decision.to_dict()})

        async def enforce_budget(decision: BudgetDecision) -> None:
            await emit_budget_decision(decision)
            if not decision.allowed:
                raise BudgetExceededError(decision)

        async def authorize_action(action: RunAction) -> ActionAuthorization | None:
            """Authorize one concrete action and emit its structured lifecycle."""
            if action_authorizer is None:
                return None

            try:
                authorization = await action_authorizer(action)
            except ApprovalRequiredError as exc:
                await emit({"type": "action_requested", "action": exc.action.to_dict()})
                await emit({"type": "policy_decision", "decision": exc.decision.to_dict()})
                await emit({"type": "approval_required", "request": exc.request.to_dict()})
                raise
            except ActionDeniedError as exc:
                await emit({"type": "action_requested", "action": exc.action.to_dict()})
                await emit({"type": "policy_decision", "decision": exc.decision.to_dict()})
                if exc.approval_request is not None:
                    await emit({"type": "approval_required", "request": exc.approval_request.to_dict()})
                if exc.approval_decision is not None:
                    await emit({"type": "approval_decision", "decision": exc.approval_decision.to_dict()})
                await emit({"type": "action_denied", "action": exc.action.to_dict(), "message": str(exc)})
                raise

            await emit({"type": "action_requested", "action": authorization.action.to_dict()})
            await emit({"type": "policy_decision", "decision": authorization.policy_decision.to_dict()})
            if authorization.approval_request is not None:
                await emit({"type": "approval_required", "request": authorization.approval_request.to_dict()})
            if authorization.approval_decision is not None:
                await emit({"type": "approval_decision", "decision": authorization.approval_decision.to_dict()})
            return authorization

        metrics_active = self.metrics_enabled and event_callback is not None and event_metrics is not False
        needs_call_metrics = metrics_active or active_budget_enforcer.has_output_token_limit or aggregate is not None

        async def record_call_usage(metrics: LLMCallMetrics, tokens: int, profile: LLMModelProfile | None) -> None:
            """Settle an attempt before yielding to observers or admitting further effects."""
            denial = aggregate._settle(tokens, profile, metrics.usage) if aggregate is not None else None
            if metrics_active:
                await emit({"type": "llm_call_metrics", **metrics.to_dict()})
            if denial is not None:
                await enforce_budget(denial)
            await enforce_budget(active_budget_enforcer.record_output_tokens(metrics.usage.output_tokens))

        def checkpoint_ready() -> None:
            if durable is not None:
                durable.save_loop(
                    self.history,
                    steps=steps,
                    parse_failures=parse_failures,
                    tool_corrections=tool_corrections,
                    recent_actions=recent_actions,
                    pending=None,
                )

        def inject_tool_observation(tool_name: str, tool_args: dict[str, Any], result: Any) -> bool:
            """Retain an outcome even when an optional provider history hook fails."""
            try:
                self._inject_tool_call(tool_name=tool_name, tool_args=tool_args, tool_result=result)
                return False
            except Exception as exc:
                logger.warning(f"Provider tool-result history injection failed; using portable observation: {exc}")
                self.history.add_system(
                    json.dumps(
                        {
                            "type": "tool_result",
                            "tool": tool_name,
                            "result": result,
                            "observation_format": "portable_fallback",
                        },
                        default=json_history_default,
                    )
                )
                return True

        async def emit_tool_result(
            tool_name: str,
            tool_args: dict[str, Any],
            result: Any,
            action_id: str | None,
            *,
            source_metadata: dict[str, Any],
            observation_fallback: bool | None = None,
            observation_failed: bool = False,
        ) -> None:
            """Record execution success even if preparing model history fails."""
            event = {
                "type": "tool_result",
                **source_metadata,
                "step": steps,
                "tool": tool_name,
                "args": tool_args,
                "result": result,
                "action_id": action_id,
            }
            if observation_fallback is not None:
                event["observation_fallback"] = observation_fallback
            if observation_failed:
                event["observation_failed"] = True
            await emit(event)

        async def reject_tool_request(
            error: ToolRejectedError,
            *,
            tool_name: str,
            tool_args: dict[str, Any],
            phase: str,
            action_id: str | None = None,
            agent_name: str | None = None,
            agent_action: str | None = None,
            tool_observation: dict[str, Any] | None = None,
        ) -> None:
            """Deliver a no-change observation and charge one bounded correction."""
            nonlocal tool_corrections
            if action_id is None and agent_name is None:
                action_id = RunAction(kind="tool.call", name=tool_name, payload={"arguments": tool_args}).action_id
            tool_corrections += 1
            recoverable = tool_corrections <= max_tool_corrections
            rejection = error.to_dict()
            feedback = {
                "type": "agent_rejection" if agent_name is not None else "tool_rejection",
                **rejection,
                "correction": {
                    "attempt": tool_corrections,
                    "remaining": max(0, max_tool_corrections - tool_corrections),
                    "allowed": recoverable,
                    "instruction": (
                        "Correct the request using this feedback, choose another action, or explain the rejection."
                    ),
                },
            }
            if tool_observation is not None:
                fallback = inject_tool_observation(tool_observation["name"], tool_observation["args"], feedback)
            elif agent_name is None:
                fallback = inject_tool_observation(tool_name, tool_args, feedback)
            else:
                fallback = False
                try:
                    self._inject_agent_call(
                        agent_name=agent_name, agent_action=agent_action or "tool_call", agent_result=feedback
                    )
                except Exception as exc:
                    fallback = True
                    logger.warning(f"Provider agent-result history injection failed; using portable observation: {exc}")
                    self.history.add_system(
                        json.dumps(
                            {
                                "type": "agent_result",
                                "agent": agent_name,
                                "action": agent_action,
                                "result": feedback,
                                "observation_format": "portable_fallback",
                            }
                        )
                    )
            await emit(
                {
                    "type": "agent_call_rejected" if agent_name is not None else "tool_rejected",
                    **({"agent": agent_name, "action": agent_action} if agent_name is not None else {}),
                    "step": steps,
                    "tool": tool_name,
                    "args": tool_args,
                    "action_id": action_id,
                    "message": error.message,
                    "rejection": rejection,
                    "recoverable": recoverable,
                    "phase": phase,
                    "correction_count": tool_corrections,
                    "max_tool_corrections": max_tool_corrections,
                    "observation_fallback": fallback,
                }
            )
            checkpoint_ready()
            if not recoverable:
                raise ToolCorrectionLimitError(
                    tool_name=tool_name, attempts=tool_corrections, limit=max_tool_corrections, last_error=error
                ) from error

        while steps < step_limit or (durable is not None and (durable.loop_state() or {}).get("pending") is not None):
            pending_state = durable.loop_state() if durable is not None else None
            pending = pending_state.get("pending") if pending_state is not None else None
            if pending is not None:
                from protolink.llms.actions import validate_action_payload

                if cancellation_token is not None:
                    cancellation_token.raise_if_cancelled()
                action_result = LLMActionResult(
                    action=validate_action_payload(pending["action"]),
                    raw_response=pending["raw_response"],
                    native=pending["native"],
                    metadata=pending["metadata"],
                )
                tools = {name: registered_tools[name] for name in pending.get("tool_names", registered_tools)}
                action_error = None
            else:
                if cancellation_token is not None:
                    cancellation_token.raise_if_cancelled()
                if yield_after_steps is not None and steps - slice_start >= yield_after_steps:
                    # A slice cannot defer a hard stop or obtain free model work.
                    # Preview the next model turn without charging a request that
                    # has not happened. The real preflight still runs on resume.
                    await enforce_budget(active_budget_enforcer.evaluate())
                    next_usage = replace(
                        active_budget_enforcer.usage,
                        steps=active_budget_enforcer.usage.steps + 1,
                        llm_calls=active_budget_enforcer.usage.llm_calls + 1,
                    )
                    await enforce_budget(
                        active_budget_enforcer.policy.evaluate(active_budget_enforcer.budget, next_usage)
                    )
                    checkpoint_ready()
                    assert durable is not None
                    handoff = durable.prepare_handoff(steps)
                    await emit({"type": "run_yielded", "step": steps, "handoff": handoff.to_dict()})
                    durable.suspend_handoff(handoff)
                steps += 1
                await enforce_budget(active_budget_enforcer.check_next_step())
                await emit({"type": "llm_step", "step": steps})
                if tool_prompt_builder is not None:
                    tool_prompt_builder(registered_tools)
                original_system = (
                    self.history.messages_raw()[0].content
                    if hooks and tool_prompt_builder is not None and len(self.history)
                    else None
                )
                if hooks:
                    request = ModelRequest(self.history, dict(registered_tools), active_context.copy(), steps)
                    await apply_hooks(hooks, "before_model", request)
                    if request.history is not self.history:
                        raise ValueError("before_model hooks must mutate the active history, not replace it")
                    if any(
                        name not in registered_tools or tool is not registered_tools[name]
                        for name, tool in request.tools.items()
                    ):
                        raise ValueError("before_model hooks may remove tools, not introduce or replace them")
                    tools = request.tools
                if tool_prompt_builder is not None and set(tools) != set(registered_tools):
                    edited_system = self.history.messages_raw()[0].content if len(self.history) else None
                    tool_prompt_builder(tools)
                    if edited_system is not None and edited_system != original_system:
                        self.history.set_system(edited_system)
                if context_policy is not None:
                    prepared = context_policy.prepare(
                        self.history, context_window=getattr(self.metrics_profile, "context_window", None)
                    )
                    await emit({"type": "context_compacted", "step": steps, **prepared})
                action_error: ValueError | None = None
                action_result: LLMActionResult | None = None
                call_metrics: LLMCallMetrics | None = None
                manifest: ContextManifest = build_context_manifest(
                    history=self.history,
                    query=query,
                    run_context=active_context,
                    provider=str(getattr(self, "provider", "")) or None,
                    model=self.model,
                    profile=self.metrics_profile,
                    tools=tools,
                    agent_cards=agent_cards,
                )
                manifest_payload = manifest.to_dict()
                await emit({"type": "context_prepared", "step": steps, "manifest": manifest_payload})
                # Aggregate admission must wait for the model slot and for
                # routing to select the applicable price, even on attempt one.
                if aggregate is None:
                    await enforce_budget(
                        active_budget_enforcer.check_llm_call(input_tokens=manifest.total_estimated_tokens)
                    )
                    checkpoint_ready()

                if metrics_active:
                    context_usage: LLMContextUsage = context_usage_from_tokens(
                        manifest.total_estimated_tokens,
                        self.metrics_profile,
                        estimated=True,
                    )
                    await emit(
                        {
                            "type": "llm_context",
                            "step": steps,
                            "provider": self.provider,
                            "model": self.model,
                            "manifest": manifest_payload,
                            "context": context_usage.to_dict(),
                        }
                    )

                # ─────────────────────────────────────────────────────────────────
                # Step 1: Ask the LLM adapter for one typed action
                # ─────────────────────────────────────────────────────────────────
                attempt_count = 0
                attempt_profile = self.metrics_profile
                stream_state = {"output_exposed": False}

                async def before_llm_attempt(
                    attempt: int,
                    current_step: int = steps,
                    input_tokens: int = manifest.total_estimated_tokens,
                    current_manifest: dict[str, Any] = manifest_payload,
                ) -> None:
                    nonlocal attempt_count, attempt_profile
                    if cancellation_token is not None:
                        cancellation_token.raise_if_cancelled()
                    if aggregate is not None:
                        attempt_profile = self._attempt_profile()
                        await enforce_budget(aggregate._reserve(input_tokens, attempt_profile, active_budget_enforcer))
                    elif attempt > 1:
                        await enforce_budget(active_budget_enforcer.evaluate())
                        await enforce_budget(active_budget_enforcer.check_llm_call(input_tokens=input_tokens))
                    attempt_count = attempt
                    checkpoint_ready()
                    await emit(
                        {
                            "type": "llm_call_started",
                            "step": current_step,
                            "attempt": attempt,
                            "provider": self.provider,
                            "model": self.model,
                            "streaming": streaming,
                            "manifest": current_manifest,
                        }
                    )

                async def on_llm_retry(
                    failed_attempt: int,
                    exc: Exception,
                    delay: float,
                    current_step: int = steps,
                ) -> None:
                    await emit(
                        {
                            "type": "llm_retry",
                            "step": current_step,
                            "reason": "transient_error",
                            "attempt": failed_attempt,
                            "next_attempt": failed_attempt + 1,
                            "retry_in_seconds": round(delay, 3),
                            "error_type": type(exc).__name__,
                            "message": str(exc),
                        }
                    )

                call_started_at = perf_counter()
                try:
                    if streaming:

                        async def stream_action(
                            current_step=steps, current_stream_state=stream_state, current_tools=tools
                        ):
                            async def emit_chunk(chunk: str) -> None:
                                current_stream_state["output_exposed"] = True
                                await emit({"type": "llm_chunk", "step": current_step, "content": chunk})

                            return await self.call_action_stream(
                                self.history,
                                tools=current_tools,
                                agent_callback_available=agent_callback is not None,
                                agent_cards=agent_cards,
                                chunk_callback=emit_chunk,
                            )

                        def allow_stream_retry(_exc: Exception, current_stream_state=stream_state) -> bool:
                            return not current_stream_state["output_exposed"]

                        action_result = await self._call_with_retry(
                            stream_action,
                            _before_attempt=before_llm_attempt,
                            _on_retry=on_llm_retry,
                            _retry_predicate=allow_stream_retry,
                        )
                        raw_response = action_result.raw_response
                    else:
                        action_result = await self._call_with_retry(
                            self.call_action,
                            self.history,
                            tools=tools,
                            agent_callback_available=agent_callback is not None,
                            agent_cards=agent_cards,
                            _before_attempt=before_llm_attempt,
                            _on_retry=on_llm_retry,
                        )
                        raw_response = action_result.raw_response
                    latency_ms = round((perf_counter() - call_started_at) * 1000, 3)
                    response_metadata = dict(action_result.metadata if action_result is not None else {})
                    response_metadata["attempts"] = attempt_count
                    response_metadata["retry_attempts"] = max(attempt_count - 1, 0)
                    if needs_call_metrics and action_result is not None:
                        call_metrics = build_call_metrics(
                            step=steps,
                            provider=str(getattr(self, "provider", "")) or None,
                            model=self.model,
                            latency_ms=latency_ms,
                            input_value=self.history,
                            output_value=action_result.raw_response,
                            profile=attempt_profile,
                            provider_usage=response_metadata.get("usage"),
                            streaming=streaming,
                            native=action_result.native,
                        )
                        response_metadata["metrics"] = call_metrics.to_dict()
                        await record_call_usage(call_metrics, manifest.total_estimated_tokens, attempt_profile)
                    await emit(
                        {
                            "type": "llm_call_completed",
                            "step": steps,
                            "provider": self.provider,
                            "model": self.model,
                            "latency_ms": latency_ms,
                            "attempts": attempt_count,
                            "streaming": streaming,
                            "native": action_result.native if action_result is not None else False,
                            "metrics": call_metrics.to_dict() if call_metrics else None,
                            "budget": active_budget_enforcer.usage.to_dict(),
                        }
                    )
                    await emit(
                        {
                            "type": "llm_response",
                            "step": steps,
                            "streaming": streaming,
                            "native": action_result.native if action_result is not None else False,
                            "metadata": response_metadata,
                            "metrics": call_metrics.to_dict() if call_metrics else None,
                        }
                    )
                    # Runtime budgets are checked after every physical operation as
                    # well as before the next step. This catches a call that itself
                    # crossed the configured wall-clock limit, including final calls
                    # that would otherwise return immediately.
                    await enforce_budget(active_budget_enforcer.evaluate())
                except ValueError as e:
                    action_error = e
                    if isinstance(e, ActionParseError) and e.raw_response is not None:
                        raw_response = e.raw_response
                        if needs_call_metrics:
                            failed_metrics = build_call_metrics(
                                step=steps,
                                provider=str(getattr(self, "provider", "")) or None,
                                model=self.model,
                                latency_ms=round((perf_counter() - call_started_at) * 1000, 3),
                                input_value=self.history,
                                output_value=raw_response,
                                profile=attempt_profile,
                                provider_usage=e.metadata.get("usage"),
                                streaming=streaming,
                                native=self.uses_native_action_prompt,
                            )
                            await record_call_usage(failed_metrics, manifest.total_estimated_tokens, attempt_profile)
                except BudgetExceededError:
                    raise
                except Exception as e:
                    await emit({"type": "llm_error", "step": steps, "message": str(e), "recoverable": False})
                    raise RuntimeError(f"LLM call failed at step {steps}: {e}") from e

            # ─────────────────────────────────────────────────────────────────
            # Step 2: Normalize parsed action fields
            # ─────────────────────────────────────────────────────────────────
            try:
                if action_error is not None:
                    raise action_error
                if action_result is None:
                    raise ValueError("LLM adapter did not return an action result")
                from protolink.agents.worker_tools import normalize_worker_action

                action_obj = normalize_worker_action(action_result.action, tools)
                if action_obj is not action_result.action:
                    facade_action = action_result.action
                    assert isinstance(facade_action, ToolCallAction)
                    action_result = LLMActionResult(
                        action=action_obj,
                        raw_response=action_result.raw_response,
                        native=action_result.native,
                        metadata={
                            **action_result.metadata,
                            "worker_tool": {
                                "name": facade_action.tool,
                                "args": copy.deepcopy(facade_action.args),
                            },
                        },
                    )
                raw_response = action_result.raw_response
                action = action_obj.type
                payload = action_obj.model_dump(exclude_none=True)
                parse_failures = 0  # Reset on success
                if cancellation_token is not None:
                    cancellation_token.raise_if_cancelled()
            except ValueError as e:
                parse_failures += 1
                await emit(
                    {
                        "type": "llm_parse_error",
                        "step": steps,
                        "message": str(e),
                        "parse_failures": parse_failures,
                        "retry_count": parse_failures,
                        "recoverable": parse_failures < max_parse_failures,
                    }
                )
                if parse_failures >= max_parse_failures:
                    raise InferParseError(
                        attempts=parse_failures,
                        step=steps,
                        raw_response=e.raw_response if isinstance(e, ActionParseError) else None,
                        last_error=e,
                    ) from e
                self.history.add_system(
                    _action_correction_message(
                        e,
                        tools=tools,
                        agent_callback_available=agent_callback is not None,
                    )
                )
                checkpoint_ready()
                continue

            # ─────────────────────────────────────────────────────────────────
            # Step 3: Deduplication detection for repeated actions
            # ─────────────────────────────────────────────────────────────────
            if durable is not None:
                durable.slot = f"{durable.part_key}:{steps}"
                durable.save_loop(
                    self.history,
                    steps=steps,
                    parse_failures=parse_failures,
                    tool_corrections=tool_corrections,
                    recent_actions=recent_actions,
                    pending={
                        "action": action_obj.model_dump(exclude_none=True),
                        "raw_response": raw_response,
                        "native": action_result.native,
                        "metadata": action_result.metadata,
                        "tool_names": list(tools),
                    },
                )
            await emit({"type": "llm_action", "step": steps, "action": action, "payload": payload})

            # Final actions have no side effect to deduplicate and should be
            # returned immediately even if their content repeats earlier text.
            if isinstance(action_obj, FinalAction):
                content = action_obj.content
                if hooks:
                    final = FinalResponse(copy.deepcopy(content), active_context.copy(), steps)
                    await apply_hooks(hooks, "before_complete", final)
                    content = final.content
                self.history.add_assistant(
                    json.dumps({"type": "final", "content": content}, default=json_history_default)
                    if hooks
                    else raw_response
                )
                await emit({"type": "llm_final", "step": steps, "content": content, "final": True})
                checkpoint_ready()
                return Part("infer_output", content)

            action_signature = self._compute_action_signature(action_obj)
            if action_signature in recent_actions:
                # Detected repeated action - inject guidance to prevent infinite loop
                await emit(
                    {
                        "type": "llm_retry",
                        "step": steps,
                        "reason": "duplicate_action",
                        "action": action,
                        "payload": payload,
                    }
                )
                self.history.add_system(
                    f"You have already performed this action: {action}. "
                    f"The result is in your context. Please proceed with your task - "
                    f"either produce a 'final' response or take a different action."
                )
                checkpoint_ready()
                continue

            # ─────────────────────────────────────────────────────────────────
            # Step 4: Handle action types
            # ─────────────────────────────────────────────────────────────────
            if isinstance(action_obj, ToolCallAction):
                # Add assistant call to history before result
                self.history.add_assistant(raw_response)

                # Validate tool_call payload
                tool_name = action_obj.tool
                tool_args = action_obj.args

                if tool_name not in tools:
                    available = list(tools.keys())
                    await reject_tool_request(
                        ToolRejectedError(
                            f"Unknown tool: {tool_name}"
                            if available
                            else (
                                "The `tool_call` was structurally valid, but no local tools are available "
                                "for this inference. Choose another action, such as `final`."
                            ),
                            code="unknown_tool",
                            details={"available_tools": available},
                            suggestion="Choose an available tool or another action, such as final.",
                        ),
                        tool_name=tool_name,
                        tool_args=tool_args,
                        phase="validation",
                    )
                    continue

                tool = tools[tool_name]

                try:
                    tool_args = self._validate_tool_arguments(tool, tool_args)
                except (TypeError, ValueError) as e:
                    await reject_tool_request(
                        ToolRejectedError(
                            f"Tool '{tool_name}' arguments were invalid: {e}",
                            code="invalid_arguments",
                            suggestion="Check the tool's input schema and correct the arguments.",
                        ),
                        tool_name=tool_name,
                        tool_args=tool_args,
                        phase="validation",
                    )
                    continue

                tool_rejection: ToolRejectedError | None = None
                rejection_phase = "preparation"
                action_id = None
                try:
                    if cancellation_token is not None:
                        cancellation_token.raise_if_cancelled()
                    runtime_action = RunAction(
                        kind="tool.call",
                        name=tool_name,
                        payload={"arguments": tool_args},
                        capabilities=frozenset(getattr(tool, "capabilities", None) or ()),
                        description=getattr(tool, "description", None) or None,
                    )
                    action_id = runtime_action.action_id
                    authorization = await authorize_action(runtime_action)
                    if authorization is not None:
                        authorized_arguments = authorization.action.payload.get("arguments", tool_args)
                        if not isinstance(authorized_arguments, dict):
                            raise TypeError("Authorized tool action payload.arguments must be a dictionary")
                        tool_args = self._validate_tool_arguments(tool, authorized_arguments)
                        action_id = authorization.action.action_id
                    await enforce_budget(active_budget_enforcer.evaluate())
                    if durable is None or not durable.tool_charged:
                        await enforce_budget(active_budget_enforcer.check_tool_call())
                        if durable is not None:
                            durable.mark_tool_charged()
                    await emit(
                        {
                            "type": "tool_start",
                            "step": steps,
                            "tool": tool_name,
                            "args": tool_args,
                            "action_id": action_id,
                        }
                    )
                    rejection_phase = "execution"
                    try:
                        if authorization is not None:
                            from protolink.core.execution import ToolExecution, execute_authorized_tool

                            tool_result = await execute_authorized_tool(
                                tool,
                                ToolExecution(
                                    authorization,
                                    active_context,
                                    active_budget_enforcer,
                                    cancellation_token,
                                    as_json=True,
                                ),
                                # Inference emits its own receipts with result visibility applied.
                                # Prepared tools can still emit progress through execution.emit().
                                emit_events=False,
                            )
                        else:
                            if cancellation_token is not None:
                                cancellation_token.raise_if_cancelled()
                            tool_result = await _dispatch_tool(tool, tool_args)
                    except ToolRejectedError as error:
                        tool_rejection = error
                        tool_result = None
                except ToolRejectedError as error:
                    # Preparation may explicitly reject without effects before
                    # policy, approval or tool accounting. Ordinary failures
                    # remain terminal; cancellation and hard budgets still win.
                    if active_context.canceled:
                        raise asyncio.CancelledError(active_context.cancel_reason) from None
                    if cancellation_token is not None:
                        cancellation_token.raise_if_cancelled()
                    await enforce_budget(active_budget_enforcer.evaluate())
                    tool_rejection = error
                    tool_result = None
                except ActionPolicyError:
                    raise
                except DurableExecutionError:
                    raise
                except BudgetExceededError:
                    raise
                except asyncio.CancelledError as exc:
                    await emit(
                        {
                            "type": "tool_canceled",
                            "step": steps,
                            "tool": tool_name,
                            "args": tool_args,
                            "action_id": action_id,
                            "message": str(exc) or "Tool execution canceled",
                            "recoverable": False,
                        }
                    )
                    raise
                except Exception as e:
                    await emit(
                        {
                            "type": "tool_error",
                            "step": steps,
                            "tool": tool_name,
                            "args": tool_args,
                            "action_id": action_id,
                            "error": e.to_dict()
                            if isinstance(e, ToolOutputError)
                            else {"code": type(e).__name__, "message": str(e)},
                            "message": str(e),
                            "recoverable": False,
                        }
                    )
                    if isinstance(e, ToolOutputError):
                        raise
                    raise RuntimeError(f"Tool '{tool_name}' execution failed: {e}") from e

                if tool_rejection is not None:
                    await reject_tool_request(
                        tool_rejection,
                        tool_name=tool_name,
                        tool_args=tool_args,
                        phase=rejection_phase,
                        action_id=action_id,
                    )
                    continue

                source_metadata = _source_metadata(tool, tool_result)
                if durable is not None and durable.reconciled:
                    source_metadata["reconciled"] = True
                history_tool_result = _history_safe_result(tool_result)
                execution_tool_result = (
                    _history_safe_result(history_tool_result, snapshot=True) if expose_tool_results else None
                )

                try:
                    if hooks:
                        observation = ToolObservation(
                            tool_name, copy.deepcopy(history_tool_result), active_context.copy(), steps
                        )
                        await apply_hooks(hooks, "after_tool", observation)
                        history_tool_result = observation.result
                    if (
                        context_policy is not None
                        and tool_name != "read_context_artifact"
                        and not getattr(tool, "_protolink_ephemeral_result", False)
                    ):
                        history_tool_result = context_policy.observation(history_tool_result)
                    observation_start = len(self.history)
                    observation_fallback = inject_tool_observation(tool_name, tool_args, history_tool_result)
                    if context_policy is not None:
                        from protolink.llms.context_policy import CONTEXT_OBSERVATION_KEY

                        marker = {"tool": tool_name}
                        if isinstance(history_tool_result, dict) and "context_artifact" in history_tool_result:
                            marker["context_artifact"] = history_tool_result["context_artifact"]
                        for message in self.history.messages_raw()[observation_start:]:
                            message.metadata[CONTEXT_OBSERVATION_KEY] = marker
                    if getattr(tool, "_protolink_ephemeral_result", False):
                        marker = {
                            "tool": tool_name,
                            "knowledge": getattr(tool, "_protolink_knowledge_name", None),
                        }
                        for message in self.history.messages_raw()[observation_start:]:
                            message.metadata[EPHEMERAL_TOOL_OBSERVATION_KEY] = marker
                except BaseException:
                    # The tool already returned; hook failure or cancellation
                    # cannot turn that completed operation into a failed tool.
                    await emit_tool_result(
                        tool_name,
                        tool_args,
                        execution_tool_result if expose_tool_results else history_tool_result,
                        action_id,
                        source_metadata=source_metadata,
                        observation_failed=True,
                    )
                    raise
                await emit_tool_result(
                    tool_name,
                    tool_args,
                    execution_tool_result if expose_tool_results else history_tool_result,
                    action_id,
                    source_metadata=source_metadata,
                    observation_fallback=observation_fallback,
                )
                remember_action(action_signature)
                # A completed tool may already have committed a side effect.
                # Record it before honoring a cancellation or runtime overrun;
                # the next loop preflight prevents any further dispatch.
                checkpoint_ready()
                continue

            elif isinstance(action_obj, AgentCallAction):
                self.history.add_assistant(raw_response)
                facade_call = action_result.metadata.get("worker_tool")
                tool_observation = facade_call if isinstance(facade_call, dict) else None
                if not agent_callback:
                    alternatives = "`final`"
                    if tools:
                        alternatives += " or `tool_call` with an available local tool"
                    await reject_tool_request(
                        ToolRejectedError(
                            "The `agent_call` was structurally valid, but no agent delegation route is available "
                            f"for this inference. Choose {alternatives} instead.",
                            code="delegation_unavailable",
                        ),
                        tool_name=f"{action_obj.agent}.{action_obj.tool or action_obj.action}",
                        tool_args=action_obj.args or {},
                        phase="validation",
                        agent_name=action_obj.agent,
                        agent_action=action_obj.action,
                        tool_observation=tool_observation,
                    )
                    continue

                # Validate agent_call payload
                agent_name = action_obj.agent
                agent_action = action_obj.action
                if durable is None or durable.entry is None:
                    try:
                        payload = validate_delegation_request(
                            agent_name, agent_action, payload, agent_cards, agent_chain=active_context.agent_chain
                        )
                    except ToolRejectedError as error:
                        await reject_tool_request(
                            error,
                            tool_name=f"{agent_name}.{action_obj.tool or agent_action}",
                            tool_args=action_obj.args or {},
                            phase="validation",
                            agent_name=agent_name,
                            agent_action=agent_action,
                            tool_observation=tool_observation,
                        )
                        continue

                delegation_rejection: ToolRejectedError | None = None
                action_id = None
                try:
                    if cancellation_token is not None:
                        cancellation_token.raise_if_cancelled()
                    runtime_action = RunAction(
                        kind="agent.call",
                        name=agent_name,
                        payload=payload,
                        capabilities=frozenset({"agent.delegate"}),
                        description=f"Delegate {agent_action} action to agent '{agent_name}'",
                    )
                    action_id = runtime_action.action_id
                    authorization = await authorize_action(runtime_action)
                    action_id = (
                        authorization.action.action_id if authorization is not None else runtime_action.action_id
                    )
                    await enforce_budget(active_budget_enforcer.evaluate())
                    await emit(
                        {
                            "type": "agent_call_start",
                            "step": steps,
                            "agent": agent_name,
                            "action": agent_action,
                            "payload": payload,
                            "action_id": action_id,
                        }
                    )
                    try:
                        agent_result = await agent_callback(agent_name, agent_action, payload)
                    except ToolRejectedError as error:
                        delegation_rejection = error
                        agent_result = None
                except ActionPolicyError:
                    raise
                except DurableExecutionError:
                    raise
                except BudgetExceededError:
                    raise
                except Exception as e:
                    await emit(
                        {
                            "type": "agent_call_error",
                            "step": steps,
                            "agent": agent_name,
                            "action": agent_action,
                            "action_id": action_id,
                            **({"error": e.to_dict()} if isinstance(e, ToolOutputError) else {}),
                            "message": str(e),
                            "recoverable": False,
                        }
                    )
                    if isinstance(e, ToolOutputError):
                        raise
                    raise RuntimeError(f"Agent call to '{agent_name}' failed: {e}") from e

                if delegation_rejection is not None:
                    await reject_tool_request(
                        delegation_rejection,
                        tool_name=f"{agent_name}.{action_obj.tool or agent_action}",
                        tool_args=action_obj.args or {},
                        phase="dispatch",
                        agent_name=agent_name,
                        agent_action=agent_action,
                        action_id=action_id,
                        tool_observation=tool_observation,
                    )
                    continue

                if tool_observation is not None:
                    from protolink.agents.worker_tools import worker_result

                    agent_result = worker_result(action_obj, agent_result)
                history_agent_result = _history_safe_result(agent_result)
                observation_fallback = False
                try:
                    if tool_observation is not None:
                        observation_fallback = inject_tool_observation(
                            tool_observation["name"], tool_observation["args"], history_agent_result
                        )
                    else:
                        self._inject_agent_call(
                            agent_name=agent_name,
                            agent_action=agent_action,
                            agent_result=history_agent_result,
                        )
                except Exception as exc:
                    observation_fallback = True
                    logger.warning(f"Provider agent-result history injection failed; using portable observation: {exc}")
                    self.history.add_system(
                        json.dumps(
                            {
                                "type": "agent_result",
                                "agent": agent_name,
                                "action": agent_action,
                                "result": history_agent_result,
                                "observation_format": "portable_fallback",
                            },
                            default=json_history_default,
                        )
                    )
                await emit(
                    {
                        "type": "agent_call_result",
                        "step": steps,
                        "agent": agent_name,
                        "action": agent_action,
                        "result": history_agent_result,
                        "action_id": action_id,
                        "observation_fallback": observation_fallback,
                    }
                )
                remember_action(action_signature)
                # Delegation can also commit remote side effects. Preserve its
                # receipt and enforce stop conditions at the next boundary.
                checkpoint_ready()
                continue

            else:
                # Unknown action type - guide LLM to valid actions
                self.history.add_system(
                    f"Unknown action type: '{action}'. Valid actions are:\n"
                    f"- 'final': Produce final response\n"
                    f"- 'tool_call': Execute a tool\n"
                    f"- 'agent_call': Delegate to another agent"
                )
                checkpoint_ready()
                continue

        if yield_after_steps is not None and active_context.budget.max_steps is not None:
            await enforce_budget(active_budget_enforcer.check_next_step())
        raise RuntimeError(
            f"Maximum inference steps ({step_limit}) exceeded without producing final response. "
            f"The LLM may be stuck in a loop. Consider simplifying the task or checking prompts."
        )

    def _compute_action_signature(self, action: LLMAction) -> str:
        """
        Compute a unique signature for an action to detect duplicates.

        This enables deduplication detection to prevent infinite loops where the LLM repeatedly produces the same
        action with identical parameters.

        Parameters
        ----------
        action : LLMAction
            The action model instance.

        Returns
        -------
        str
            A deterministic string signature uniquely identifying this action.
        """
        import hashlib

        def canonical(value: Any) -> str:
            return json.dumps(value, sort_keys=True, default=json_history_default)

        if isinstance(action, ToolCallAction):
            key = f"tool_call:{action.tool}:{canonical(action.args or {})}"
        elif isinstance(action, AgentCallAction):
            if action.action == "tool_call":
                key = f"agent_call:{action.agent}:tool_call:{action.tool}:{canonical(action.args or {})}"
            else:
                key = f"agent_call:{action.agent}:infer:{action.prompt or ''}"
        else:
            # For final or other actions, use content as the source material.
            content = getattr(action, "content", "")
            key = f"final:{content}"

        # Keep the deduplication window bounded even when model arguments or
        # delegated prompts are very large.
        return hashlib.sha256(key.encode()).hexdigest()

    @staticmethod
    def _validate_tool_arguments(tool: BaseTool, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """Validate and lightly coerce model-proposed arguments before execution.

        Native :class:`Tool` instances own richer validation that includes resolved annotations. Protocol-compatible
        custom tools still receive schema and callable-signature validation here, which keeps malformed small-model
        calls recoverable without mistaking a ``TypeError`` raised by the tool body for a bad argument list.
        """
        validate_args = getattr(tool, "validate_args", None)
        if getattr(tool, "_protolink_validates_args", False) and callable(validate_args):
            return validate_args(arguments)

        signature: inspect.Signature | None = None
        if callable(tool):
            try:
                signature = inspect.signature(tool)
            except (TypeError, ValueError):
                signature = None
        return validate_tool_args(
            arguments,
            getattr(tool, "input_schema", None),
            signature=signature,
        )

    def _parse_infer_response(
        self,
        response: str,
        *,
        tools: dict[str, BaseTool] | None = None,
        agent_cards: list[Any] | None = None,
    ) -> LLMAction:
        """Parse a raw model response into a validated runtime action."""
        return parse_infer_response(response, tools=tools, agent_cards=agent_cards)

    @staticmethod
    def _repair_fallback_action_payload(
        data: Any,
        *,
        tools: dict[str, BaseTool],
        agent_cards: list[Any],
    ) -> Any:
        """Compatibility wrapper for fallback action repair."""
        return repair_fallback_action_payload(data, tools=tools, agent_cards=agent_cards)

    @staticmethod
    def _parse_function_call_shorthand(value: str | None) -> tuple[str, dict[str, Any], str | None] | None:
        """Compatibility wrapper for literal function-call shorthand parsing."""
        return parse_function_call_shorthand(value)

    @staticmethod
    def _infer_unique_agent_for_tool(tool_name: str, agent_cards: list[Any]) -> str | None:
        """Compatibility wrapper for delegated-tool agent inference."""
        return infer_unique_agent_for_tool(tool_name, agent_cards)

    @staticmethod
    def _format_validation_errors(exc: Any) -> str:
        """Compatibility wrapper for validation diagnostics formatting."""
        return format_validation_errors(exc)

    async def _call_with_retry(
        self,
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """
        Execute a callable with exponential backoff and jitter on transient failures.

        This method wraps LLM API calls to handle transient errors gracefully:
        - HTTP 429 (rate limit) / 529 (overloaded)
        - HTTP 5xx (server errors)
        - Connection timeouts and network errors

        Non-transient errors (e.g. authentication failures, invalid requests) are raised immediately without consuming
        the retry budget.

        The backoff schedule uses exponential delay with random jitter to prevent the "thundering herd" problem when
        multiple agents hit rate limits simultaneously.

        Parameters
        ----------
        fn : Callable
            The function to execute. May be sync or async.
        *args : Any
            Positional arguments forwarded to ``fn``.
        **kwargs : Any
            Keyword arguments forwarded to ``fn``. The retry controls ``max_retries``, ``base_delay`` and ``max_delay``
            may be provided as keyword-only values and are consumed before calling ``fn``. Private runtime hooks
            ``_before_attempt``, ``_on_retry`` and ``_retry_predicate`` are likewise consumed by this wrapper.
        max_retries : int
            Maximum number of retry attempts. Defaults to 3.
        base_delay : float
            Initial delay in seconds before the first retry. Defaults to 1.0.
        max_delay : float
            Maximum delay cap in seconds. Defaults to 30.0.

        Returns
        -------
        Any
            The return value of ``fn``.

        Raises
        ------
        Exception
            The last exception encountered if all retries are exhausted, or immediately for non-transient errors.
        """
        import asyncio
        import random

        max_retries = int(kwargs.pop("max_retries", 3))
        base_delay = float(kwargs.pop("base_delay", 1.0))
        max_delay = float(kwargs.pop("max_delay", 30.0))
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if base_delay < 0 or max_delay < 0:
            raise ValueError("base_delay and max_delay must be non-negative")
        before_attempt = kwargs.pop("_before_attempt", None)
        on_retry = kwargs.pop("_on_retry", None)
        retry_predicate = kwargs.pop("_retry_predicate", None)
        aggregate = current_swarm_budget()
        slots = aggregate._slots if aggregate is not None else None
        last_exception: Exception | None = None

        for attempt in range(max_retries + 1):
            try:
                # Release before a backoff, tool or delegation so a parent
                # never waits for a child while holding the final slot.
                async with slots if slots is not None else nullcontext():
                    if before_attempt is not None:
                        hook_result = before_attempt(attempt + 1)
                        if inspect.isawaitable(hook_result):
                            await hook_result
                    # Preserve request-local history and private dependencies
                    # while running synchronous provider SDKs off the event loop.
                    from protolink.core.workers import run_sync

                    result = (
                        fn(*args, **kwargs) if inspect.iscoroutinefunction(fn) else await run_sync(fn, *args, **kwargs)
                    )
                    if inspect.isawaitable(result):
                        return await result
                    return result
            except Exception as e:
                last_exception = e

                # Determine if this is a retryable (transient) error
                if not self._is_transient_error(e):
                    raise
                if retry_predicate is not None and not retry_predicate(e):
                    raise

                if attempt >= max_retries:
                    raise

                # Exponential backoff with jitter
                delay = min(base_delay * (2**attempt), max_delay)
                jitter = random.uniform(0, delay * 0.5)
                retry_delay = delay + jitter
                if on_retry is not None:
                    hook_result = on_retry(attempt + 1, e, retry_delay)
                    if inspect.isawaitable(hook_result):
                        await hook_result
                await asyncio.sleep(retry_delay)

        # Should never reach here, but satisfy the type checker
        if last_exception is None:
            raise RuntimeError("retry loop exited without returning a result or capturing an exception")
        raise last_exception

    @staticmethod
    def _is_transient_error(exc: Exception) -> bool:
        """
        Determine whether an exception represents a transient failure worth retrying.

        Checks for:
        - HTTP status codes 429 (rate limit), 529 (overloaded) and 5xx (server errors)
        - Connection-related errors (timeout, refused, reset)
        - Provider-specific rate limit / overloaded exception types

        Args:
            exc: The exception to classify.

        Returns:
            True if the error is transient and the call should be retried.
        """
        # Neither a budget amount nor text from a malformed model response
        # is a transport signal. Charge the response before any correction.
        if isinstance(exc, BudgetExceededError | ActionParseError):
            return False
        # Check common direct and response-wrapped HTTP status fields used by
        # provider SDKs (OpenAI, Anthropic, httpx2, requests and compatibles).
        response = getattr(exc, "response", None)
        status_candidates = (
            getattr(exc, "status_code", None),
            getattr(exc, "status", None),
            getattr(exc, "code", None),
            getattr(response, "status_code", None),
            getattr(response, "status", None),
        )
        for raw_status in status_candidates:
            if isinstance(raw_status, bool):
                continue
            if isinstance(raw_status, str) and raw_status.isdigit():
                raw_status = int(raw_status)
            if isinstance(raw_status, int) and (raw_status in {429, 529} or 500 <= raw_status < 600):
                return True

        # Check exception class name for provider-specific rate limit types
        exc_name = type(exc).__name__.lower()
        transient_name_fragments = (
            "ratelimit",
            "overloaded",
            "timeout",
            "connectionerror",
            "serviceunavailable",
            "internalservererror",
        )
        if any(fragment in exc_name for fragment in transient_name_fragments):
            return True

        # Check for connection-level errors
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return True

        # Check the string representation as a last resort
        msg = str(exc).lower()
        if any(
            keyword in msg
            for keyword in (
                "rate limit",
                "overloaded",
                "timeout",
                "timed out",
                "connection",
                "service unavailable",
                "temporarily unavailable",
            )
        ):
            return True
        if re.search(r"\b(?:429|529|5\d{2})\b", msg):
            return True

        return False

    def get_action_schema(self) -> dict[str, Any]:
        """Get the exact Pydantic JSON schema for the runtime action union."""
        from protolink.llms.actions import ACTION_ADAPTER

        return ACTION_ADAPTER.json_schema()

    def get_prompt_action_schema(self) -> dict[str, Any]:
        """Get the root-object JSON schema used by prompt fallback adapters.

        Native tool-capable providers should expose each real tool as a native function/tool declaration instead of
        using this schema for every action. The schema exists for JSON-mode fallbacks that can constrain a single
        response object but cannot represent provider-native tool calls.
        """
        return prompt_action_schema()

    def get_openai_action_schema(self) -> dict[str, Any]:
        """Compatibility alias for the prompt fallback action schema.

        OpenAI-native action acquisition no longer uses this method because a generic action schema cannot safely
        express dynamic tool arguments under strict structured outputs. Use provider tools instead.
        """
        return self.get_prompt_action_schema()

    def get_inlined_action_schema(self) -> dict[str, Any]:
        """Get the JSON schema for LLMAction with all reference definitions inlined."""
        from protolink.llms.actions import inline_refs

        return inline_refs(self.get_action_schema())

    def _inject_tool_call(
        self,
        *,
        tool_name: str,
        tool_args: dict[str, Any],
        tool_result: Any,
    ) -> None:
        """
        Handle the completion of a tool invocation and inject its result into the conversation history in a
        provider-agnostic way.

        This default implementation serializes the tool execution result into a system message, allowing the model to
        observe the outcome of the tool call without relying on provider-specific message roles (e.g. `role="tool"`).

        The message is intentionally added as a system message to:
        - Maintain compatibility across LLM providers (OpenAI, Anthropic, Ollama, etc.)
        - Avoid strict role validation errors imposed by some APIs
        - Preserve a single, unified inference loop in the base `LLM` class

        Subclasses representing providers with native tool-calling semantics SHOULD override this method.

        Such providers typically require:
        - A dedicated message role (e.g. `role="tool"`)
        - A correlation identifier linking the tool result to the originating assistant tool call (e.g. `tool_call_id`)
        - The tool result in a user or assistant message

        In these cases, the subclass implementation should translate the completed tool execution into the exact message
        structure expected by the provider's API and append it to the conversation history accordingly.

        This design allows provider-specific protocol requirements to be encapsulated entirely within the subclass,
        while preserving a single, shared inference loop in the base `LLM` class. The base loop remains unaware of
        message role constraints, correlation identifiers, or transport-level validation rules.

        Parameters
        ----------
        tool_name : str
            The name of the tool that was invoked by the model.

        tool_args : dict[str, Any]
            The arguments that were passed to the tool by the model.
            This is provided for observability and debugging purposes and is not used directly in the default
            implementation.

        tool_result : Any
            The result returned by the tool execution. This value must be JSON-serializable or convertible to a string
            representation.

        Returns
        -------
        None
            This method mutates the internal conversation history in-place and does not return a value.
        """
        self.history.add_system(
            json.dumps(
                {
                    "type": "tool_result",
                    "tool": tool_name,
                    "result": tool_result,
                },
                default=json_history_default,
            )
        )

    def _inject_agent_call(
        self,
        *,
        agent_name: str,
        agent_action: str,
        agent_result: Any,
    ) -> None:
        """
        Inject the result of an agent delegation into the conversation history.

        This method records the outcome of an agent_call action, allowing the LLM to observe the result of delegating
        work to another agent. The default implementation uses a system message with structured JSON, maintaining
        compatibility across LLM providers.

        Subclasses may override this method if they require provider-specific message formats for agent delegation
        results, though this is less common than tool-call customization.

        Parameters
        ----------
        agent_name : str
            The name of the agent that was invoked.

        agent_action : str
            The action type performed by the agent (\"tool_call\" or \"infer\").

        agent_result : Any
            The result returned by the delegated agent. Must be JSON-serializable.

        Returns
        -------
        None
            Mutates the internal conversation history in-place.
        """
        self.history.add_system(
            json.dumps(
                {
                    "type": "agent_result",
                    "agent": agent_name,
                    "action": agent_action,
                    "result": agent_result,
                },
                default=json_history_default,
            )
        )

    # ----------------------------------------------------------------------
    # Prompt management
    # ----------------------------------------------------------------------

    def build_system_prompt(
        self,
        user_instructions: str | None = None,
        agent_cards: str | None = None,
        tools: str | None = None,
        *,
        action_mode: Literal["json", "native"] | None = None,
        flow_instructions: str | None = None,
        override_system_prompt: bool = False,
        persist: bool = False,
        agent_name: str | None = None,
    ) -> str:
        """
        Build the final system prompt for the LLM.

        This function combines:
        - Base agent instructions
        - Chain of thought instructions (if enabled)
        - Tool calling prompt
        - Agent delegation prompt
        - User-provided instructions

        If any of the optional parameters are not provided, they will be omitted from the final prompt.

        Args:
            user_instructions: Optional instructions from the user to customize behavior.
            agent_cards: JSON/text describing available agents for delegation.
            tools: JSON/text describing available tools for this agent.
            action_mode: Explicit prompt protocol. ``"json"`` uses the simple Protolink JSON action contract.
                ``"native"`` uses provider tool instructions and leaves tool-call syntax to the backend. When
                omitted, the LLM's ``uses_native_action_prompt`` property is used.
            flow_instructions: Optional flow context instructions (e.g. pipeline step awareness).
            override_system_prompt: Whether to override completely the system prompt with the user defined prompt.
            persist: If True, updates the system prompt in history without wiping conversation turns.
                If False (default), resets history to only include the new system prompt.
            agent_name: The registered name of the current agent to prevent self-delegation.

        Returns:
            A fully assembled, machine-readable prompt string suitable for sending to the LLM.
        """

        if override_system_prompt:
            self.system_prompt = user_instructions or ""
        else:
            # Guardrail: Prevent agent from delegating to itself and provide ID
            agent_identity_prompt = ""
            if agent_name:
                agent_identity_prompt = (
                    f"Your registered name in the system is '{agent_name}'. "
                    f"You are executing as '{agent_name}'. Do NOT attempt to delegate tasks to yourself."
                )
            resolved_action_mode = action_mode or ("native" if self.uses_native_action_prompt else "json")
            if resolved_action_mode == "native":
                self.system_prompt = NATIVE_SYSTEM_PROMPT.format(
                    native_base_instructions=NATIVE_BASE_INSTRUCTIONS,
                    native_reasoning_instructions=NATIVE_SYSTEM_REASONING_MAP.get(self._reasoning, ""),
                    agent_identity_prompt=agent_identity_prompt,
                    native_tool_prompt=NATIVE_TOOL_PROMPT if tools else NATIVE_NO_TOOL_PROMPT,
                    native_agent_prompt=NATIVE_AGENT_LIST_PROMPT.replace("{{agent_cards_from_registry}}", agent_cards)
                    if agent_cards
                    else "",
                    user_instructions=user_instructions or "",
                    flow_instructions=flow_instructions or "",
                )
            else:
                self.system_prompt = BASE_SYSTEM_PROMPT.format(
                    base_instructions=BASE_INSTRUCTIONS,
                    reasoning_instructions=SYSTEM_REASONING_MAP.get(self._reasoning, ""),
                    agent_identity_prompt=agent_identity_prompt,
                    tool_call_prompt=TOOL_CALL_PROMPT.replace("{{tools}}", tools)
                    if tools
                    else "No tools are available for you to call. You cannot return a tool call response.",
                    agent_call_prompt=AGENT_LIST_PROMPT.replace("{{agent_cards_from_registry}}", agent_cards)
                    if agent_cards
                    else "",
                    user_instructions=user_instructions or "",
                    flow_instructions=flow_instructions or "",
                )

        if persist:
            self.history.set_system(self.system_prompt)
        else:
            self.history.reset_to_system(self.system_prompt)

        return self.system_prompt

    # ----------------------------------------------------------------------
    # Utils
    # ----------------------------------------------------------------------

    @abstractmethod
    def validate_connection(self) -> bool:
        """Validate the connection to the LLM API, server, or local model. Should handle the logging."""
        raise NotImplementedError

    # ----------------------------------------------------------------------
    # Setter methods
    # ----------------------------------------------------------------------

    @property
    def model_params(self) -> dict[str, Any]:
        """
        Model/provider-specific generation parameters.
        """
        return self._model_params

    @model_params.setter
    def model_params(self, value: dict[str, Any]) -> None:
        """Model Params Setter method.
        Correct Usage Examples:
            llm.model_params["temperature"] = 0.2  # allowed
            llm.model_params = {"temperature": 0.3}  # validated
        """
        if not isinstance(value, dict):
            raise TypeError("model_params must be a dict")
        self._model_params = value

    def set_system_prompt(self, system_prompt: str) -> None:
        """Set the system prompt for the LLM.

        Overrides the default system prompt with a custom one.

        Args:
            system_prompt: New system prompt to use
        """
        self.system_prompt = system_prompt

    # ----------------------------------------------------------------------
    # Callable interface
    # ----------------------------------------------------------------------

    def __call__(self, history: ConversationHistory) -> str:
        """Make the LLM instance callable.

        Allows using the LLM as a function: llm(history) -> str

        Args:
            history: Conversation history to use

        Returns:
            str: Response from the LLM
        """
        return self.call(history)

    def __str__(self) -> str:
        """String representation of the LLM instance."""
        return f"{self.provider} {self.model_type}"

    def __repr__(self) -> str:
        """Detailed string representation of the LLM instance."""
        return self.__str__()


class SyncLLM:
    """Synchronous wrapper around LLM.

    This class provides blocking equivalents of async methods for use in:
    - scripts
    - CLI tools
    - notebooks without async support

    Internally uses `asyncio.run()` to execute async operations.

    Warning:
        This API should NOT be used inside an active event loop (e.g., FastAPI, Jupyter async cells).
    """

    def __init__(self, llm: LLM):
        self._llm = llm

    def infer(
        self,
        *,
        query: str,
        tools: dict[str, BaseTool],
        agent_callback: Callable[[str, str, dict[str, Any]], Awaitable[Any]] | None = None,
        agent_cards: list[Any] | None = None,
        streaming: bool = False,
        event_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> Part:
        """Synchronously execute the inference loop.

        This is a blocking version of `infer()`.

        Internally runs the async implementation in a new event loop.
        """
        return asyncio.run(
            self._llm.infer(
                query=query,
                tools=tools,
                agent_callback=agent_callback,
                agent_cards=agent_cards,
                streaming=streaming,
                event_callback=event_callback,
            )
        )
