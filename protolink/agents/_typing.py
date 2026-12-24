"""Internal typing support for Agent mixins."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from protolink.agents.subagents import SubagentLimits
    from protolink.agents.worker_tools import WorkerTool
    from protolink.client import AgentClient, RegistryClient
    from protolink.core.actions import RunAction
    from protolink.core.budget import BudgetEnforcer
    from protolink.core.cancellation import CancellationToken, TaskCancellationRequest, TaskExecutionRegistry
    from protolink.core.events import EventSink
    from protolink.core.hooks import AgentHooks
    from protolink.core.policy import ActionAuthorization, ActionAuthorizer
    from protolink.core.run_context import RunBudget, RunContext
    from protolink.core.workers import SyncExecution, SyncWorkerPool
    from protolink.llms.base import LLM
    from protolink.llms.compaction import HistoryCompactionRequest, HistoryCompactionResult
    from protolink.llms.context_policy import ContextArtifacts, ContextPolicy
    from protolink.logging import BaseLogger
    from protolink.models import AgentCard, AgentSkill, Part, Task
    from protolink.rag import Knowledge, RAGAnswer, RetrievalMode, Retriever
    from protolink.server import AgentServer
    from protolink.state import State
    from protolink.state.operations import StateOperationRequest, StateOperationResult
    from protolink.storage import Storage
    from protolink.storage.durable import DurableStore
    from protolink.telemetry.base import Telemetry
    from protolink.tools import BaseTool
    from protolink.transport import Transport


class _AgentMixinBase(Protocol):
    """Structural base declaring attributes supplied by ``Agent.__init__``."""

    card: AgentCard
    tools: dict[str, BaseTool]
    sync_execution: SyncExecution
    _sync_workers: SyncWorkerPool
    expose_tool_results: bool
    knowledge: dict[str, Knowledge]
    retrieval: RetrievalMode
    skills: Literal["auto", "fixed"]
    action_authorizer: ActionAuthorizer
    registry_client: RegistryClient | None
    authenticator: Any
    credentials: str | None
    override_system_prompt: bool
    start_time: float | None

    _transport: Transport | None
    _client: AgentClient | None
    _server: AgentServer | None
    _llm: LLM | None
    _active_llm: ContextVar[tuple[str | None, LLM] | None]
    llm_factory: Callable[[], LLM | str | Awaitable[LLM | str]] | None
    _inference_support_override: bool | None
    _automatic_identity_url: str | None
    _storage: Storage
    _state: State
    _telemetry: Telemetry | None
    _telemetry_error_hooks: set[str]
    _logger: BaseLogger
    _task_executions: TaskExecutionRegistry
    _control_tasks: set[asyncio.Task[Any]]
    run_store: Any | None
    context_policy: ContextPolicy | None
    context_artifacts: ContextArtifacts
    hooks: tuple[AgentHooks, ...]
    durability: DurableStore | None
    execution_version: str
    yield_after_steps: int | None
    subagents: dict[str, Any]
    subagent_limits: SubagentLimits
    _explicit_subagent_limits: bool
    _subagent_runs: dict[str, Any]
    _session_locks: dict[str, asyncio.Lock]
    _registry_heartbeat_interval: float | None
    _registry_heartbeat_task: asyncio.Task[Any] | None
    _system_prompt: str | None
    _verbosity: Literal[0, 1, 2]
    _background_task: asyncio.Task[Any] | None
    _thread: Any
    _loop: asyncio.AbstractEventLoop | None
    _startup_exception: BaseException | None
    _ready_event: Any
    _discovery_ttl: int
    _discovery_cache: dict[str, tuple[float, list[AgentCard]]]
    _expose_chat: bool
    _a2a_enabled: bool

    def __init__(self, *args: Any, **kwargs: Any) -> None: ...

    def add_worker_tool(
        self,
        worker: str,
        *,
        name: str | None = None,
        tool: str | None = None,
        description: str | None = None,
    ) -> WorkerTool: ...

    @property
    def llm(self) -> LLM | None: ...

    @llm.setter
    def llm(self, llm: LLM | str | None) -> None: ...

    @property
    def telemetry(self) -> Telemetry | None: ...

    @telemetry.setter
    def telemetry(self, telemetry: Telemetry | None) -> None: ...

    @property
    def storage(self) -> Storage: ...

    @storage.setter
    def storage(self, storage: Storage) -> None: ...

    def get_cancellation_token(self, task_id: str) -> CancellationToken | None: ...

    async def authorize_action(
        self,
        action: RunAction,
        context: RunContext | None = None,
    ) -> ActionAuthorization: ...

    async def _authorize_tool_action(
        self,
        tool: BaseTool,
        arguments: dict[str, Any],
        context: RunContext,
    ) -> tuple[ActionAuthorization, dict[str, Any]]: ...

    async def discover_agents(self, filter_by: dict[str, Any] | None = None) -> list[AgentCard]: ...

    async def call_agent(
        self,
        agent_url: str,
        task: Task,
        *,
        protocol: Literal["auto", "protolink", "a2a"] = "auto",
        event_sink: EventSink | None = None,
    ) -> Task: ...

    async def run_task(self, task: Task) -> Task: ...

    def run_task_streaming(self, task: Task) -> AsyncIterator[Any]: ...

    async def handle_task(self, task: Task) -> Task: ...

    def handle_task_streaming(self, task: Task) -> AsyncIterator[Any]: ...

    async def cancel_task(self, request: TaskCancellationRequest) -> Task: ...

    async def compact_history(self, request: HistoryCompactionRequest) -> HistoryCompactionResult: ...

    async def describe_state(self, request: StateOperationRequest) -> StateOperationResult: ...

    async def reset_state(self, request: StateOperationRequest) -> StateOperationResult: ...

    async def compact_state(self, request: StateOperationRequest) -> StateOperationResult: ...

    def get_agent_card(self, *, as_json: bool = True) -> AgentCard | dict[str, Any]: ...

    def get_status(self, output_format: Literal["html", "json"] = "html") -> str: ...

    def get_chat(self) -> str: ...

    async def handle_chat_message(self, data: dict[str, Any]) -> dict[str, str]: ...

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
    ) -> Any: ...

    def add_tool(self, tool: BaseTool | Callable[..., Any]) -> None: ...

    def add_knowledge(self, knowledge: Knowledge | Retriever) -> Knowledge: ...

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
    ) -> RAGAnswer: ...

    def _add_skill_to_agent_card(self, skill: AgentSkill) -> None: ...

    def _resolve_skills(self, skills_mode: Literal["auto", "fixed"]) -> None: ...

    def _build_tools_prompt(self, tools: dict[str, BaseTool] | None = None) -> str | None: ...

    async def execute_tool(
        self,
        part: Part,
        *,
        task: Task | None = None,
        cancellation_token: CancellationToken | None = None,
        budget_enforcer: BudgetEnforcer | None = None,
    ) -> Part: ...

    async def call_llm(
        self,
        infer_part: Part,
        task: Task | None = None,
        *,
        streaming: bool = False,
        event_callback: Any = None,
        cancellation_token: CancellationToken | None = None,
        budget_enforcer: BudgetEnforcer | None = None,
    ) -> Part: ...

    def call_llm_stream(
        self,
        infer_part: Part,
        task: Task | None = None,
        *,
        cancellation_token: CancellationToken | None = None,
        budget_enforcer: BudgetEnforcer | None = None,
    ) -> AsyncIterator[Any]: ...
