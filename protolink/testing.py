"""Strict, local tool and delegation fixtures for the standard Agent runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from copy import copy, deepcopy
from dataclasses import dataclass, replace
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, JsonValue

from protolink.agents import Agent
from protolink.agents.sync import _run_sync_for
from protolink.agents.worker_tools import WorkerTool
from protolink.core.policy import ApprovalDecision, ApprovalRequest
from protolink.core.report import RunReport
from protolink.core.run_context import RunBudget, RunContext
from protolink.llms.actions import AgentCallAction, FinalAction, ToolCallAction
from protolink.llms.base import LLM
from protolink.models import Message, Part, Task, TaskState
from protolink.rag import Knowledge
from protolink.runtime import RunResult
from protolink.tools import BaseTool
from protolink.tools.schema import validate_tool_output

__all__ = [
    "Simulation",
    "SimulationCall",
    "SimulationResult",
    "UnexpectedCallError",
    "agent_call",
    "record_tools",
    "tool_call",
]

_UNSET = object()


def tool_call(name: str, /, **arguments: Any) -> ToolCallAction:
    """Describe a scripted model action without invoking the tool."""
    return ToolCallAction(tool=name, args=arguments)


def agent_call(name: str, request: str | ToolCallAction) -> AgentCallAction:
    """Script delegated inference with a prompt, or delegate a tool_call()."""
    if isinstance(request, ToolCallAction):
        return AgentCallAction(agent=name, action="tool_call", tool=request.tool, args=request.args)
    return AgentCallAction(agent=name, action="infer", prompt=request)


def _script_model(script: Sequence[ToolCallAction | AgentCallAction | str]) -> LLM:
    from protolink.llms import MockLLM

    if isinstance(script, str) or not script or not isinstance(script[-1], str):
        raise ValueError("A script must end with the final answer as text")
    responses = []
    for action in script[:-1]:
        if not isinstance(action, ToolCallAction | AgentCallAction):
            raise TypeError("Use tool_call() or agent_call() before the final answer")
        responses.append(action.model_dump(mode="json", exclude_none=True))
    # Wrap even JSON-looking answer text as a final action. Never let a
    # literal reply be reinterpreted as an instruction to dispatch.
    responses.append(FinalAction(content=script[-1]).model_dump(exclude_none=True))
    return MockLLM(sequential_responses=responses)


class UnexpectedCallError(AssertionError):
    """A dispatch had no matching fixture or violated the recorded sequence."""

    def __init__(self, message: str, *, result: SimulationResult | None = None):
        super().__init__(message)
        self.result = result


class _Recording(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)

    agent: str
    tool: str
    args: dict[str, JsonValue]
    result: JsonValue


def record_tools(report: RunReport) -> list[dict[str, Any]]:
    """Extract ordered, JSON-compatible tool fixtures from an existing run.

    Only completed receipts with visible arguments and results are reusable.
    This never executes code or reads private model history. Review the returned
    data before saving it, as arguments and results may contain private values.
    """
    records = []
    for item in report.tool_evidence:
        if item.outcome != "completed" or item.result_omitted or item.arguments is None or not item.agent_name:
            raise ValueError(
                f"Cannot record {item.tool_name!r}: need a completed call with visible arguments and result"
            )
        record = _Recording(agent=item.agent_name, tool=item.tool_name, args=item.arguments, result=item.result)
        records.append(record.model_dump())
    return records


def _matches(actual: Any, expected: Any) -> bool:
    """Keep distinct JSON types distinct, including nested false, zero and 0.0."""
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(_matches(v, expected[k]) for k, v in actual.items())
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(_matches(a, b) for a, b in zip(actual, expected, strict=True))
    return actual == expected


@dataclass(frozen=True)
class SimulationCall:
    """One dispatch to a fixture. A missing tool means delegated inference."""

    agent: str
    tool: str | None
    arguments: dict[str, Any]
    delegated: bool

    @property
    def name(self) -> str:
        """The target label used in call-order assertions."""
        if self.tool is None:
            return self.agent
        return f"{self.agent}.{self.tool}" if self.delegated else self.tool


@dataclass(frozen=True)
class SimulationResult(RunResult):
    """A native run result with assertions over calls that reached the fixtures."""

    calls: tuple[SimulationCall, ...] = ()

    def assert_completed(self, *, output: Any = _UNSET) -> None:
        """Require success and optionally an exact, type-sensitive output."""
        if self.status != "completed" or self.error:
            raise AssertionError(f"Expected completion, got {self.status}: {self.error}")
        if output is not _UNSET and not _matches(self.output, output):
            raise AssertionError("The completed run's output did not match the expected value")

    def assert_failed(self) -> None:
        """Require a terminal failure, excluding cancellation and interruptions."""
        if self.status != "failed":
            raise AssertionError(f"Expected failure, got {self.status}")

    def assert_tool_outcomes(self, name: str, *outcomes: str, agent: str | None = None) -> None:
        """Compare ordered tool receipts, including requests rejected before dispatch."""
        actual = tuple(
            evidence.outcome
            for evidence in self.tool_evidence
            if evidence.tool_name == name and (agent is None or evidence.agent_name == agent)
        )
        if actual != outcomes:
            raise AssertionError(f"Expected {name!r} outcomes {outcomes!r}, observed {actual!r}")

    def assert_approval_requested(self, name: str, *, approved: bool | None = None, agent: str | None = None) -> None:
        """Require an approval request and optionally its correlated decision."""
        requests = set()
        for event in self.report.events:
            if event.type != "approval.required" or (agent is not None and agent != event.agent_name):
                continue
            request = event.payload["request"]
            if request["action"]["name"] == name:
                requests.add(request["request_id"])
        if not requests:
            raise AssertionError(f"No approval requested for {name!r}")
        if approved is not None and not any(
            item["decision"]["request_id"] in requests and item["decision"]["approved"] is approved
            for item in self.report.approvals
            if item["type"] == "approval.decided"
        ):
            raise AssertionError(f"No approval decision for {name!r} matched approved={approved}")

    def _check_tool(self, name: str, expected: dict[str, Any], count: int | None) -> None:
        matches = [call for call in self.calls if call.tool == name]
        if count is not None and len(matches) != count:
            raise AssertionError(f"Expected {count} call(s) to {name!r}, observed {len(matches)}")
        if count != 0 and not any(
            all(key in call.arguments and _matches(call.arguments[key], value) for key, value in expected.items())
            for call in matches
        ):
            raise AssertionError(f"No call to {name!r} matched the requested arguments {list(expected)}")

    def assert_tool_called(self, name: str, /, **arguments: Any) -> None:
        """Require at least one call matching the supplied argument subset."""
        self._check_tool(name, arguments, None)

    def assert_tool_called_once(self, name: str, /, **arguments: Any) -> None:
        """Require exactly one call by name and check its supplied arguments."""
        self._check_tool(name, arguments, 1)

    def assert_tool_not_called(self, name: str) -> None:
        """Require zero dispatches to this tool, including delegated tools."""
        self._check_tool(name, {}, 0)

    def assert_agent_called(self, name: str, *, prompt: str | None = None, tool: str | None = None) -> None:
        """Require a delegated call, optionally matching its prompt or tool."""
        if not any(
            call.delegated
            and call.agent == name
            and (tool is None or call.tool == tool)
            and (prompt is None or (call.tool is None and call.arguments["prompt"] == prompt))
            for call in self.calls
        ):
            raise AssertionError(f"No matching delegation to {name!r}")

    def assert_call_order(self, *names: str) -> None:
        """Require the exact sequence of tool, peer and peer.tool names."""
        actual = tuple(call.name for call in self.calls)
        if actual != names:
            raise AssertionError(f"Expected call order {names!r}, observed {actual!r}")


@dataclass(frozen=True)
class _Response:
    arguments: dict[str, Any] | None
    value: Any
    error: Exception | None


class _Fixtures:
    """Per-run cursor and observations, never installed on the source agent."""

    def __init__(self, simulation: Simulation):
        self.root = simulation._agent.card.name
        self.responses = simulation._responses.copy()
        self.approvals = simulation._approvals.copy()
        self.records = simulation._records
        self.index = 0
        self.calls: list[SimulationCall] = []
        self.failure: str | None = None

    def decide(self, request: ApprovalRequest, context: RunContext) -> ApprovalDecision:
        """Respond only when the real policy has requested a decision."""
        owner = context.agent_chain[-1]
        key = (owner, request.action.name)
        if key not in self.approvals:
            self.failure = f"Unexpected approval request for {owner}.{request.action.name}"
            raise UnexpectedCallError(self.failure)
        return ApprovalDecision(approved=self.approvals[key], request_id=request.request_id, decided_by="simulation")

    def dispatch(self, agent: str, tool: str | None, arguments: dict[str, Any]) -> Any:
        self.calls.append(SimulationCall(agent, tool, deepcopy(arguments), agent != self.root))
        if tool is not None and self.records is not None:
            if self.index < len(self.records):
                expected = self.records[self.index]
                if (agent, tool) == (expected.agent, expected.tool) and _matches(arguments, expected.args):
                    self.index += 1
                    return deepcopy(expected.result)
        else:
            for response in self.responses.get((agent, tool), ()):
                if response.arguments is None or _matches(arguments, response.arguments):
                    if response.error is not None:
                        raise copy(response.error)
                    return deepcopy(response.value)
        target = agent if tool is None else f"{agent}.{tool}"
        self.failure = f"Unexpected call to {target!r} at dispatch {len(self.calls)}. Check the fixture and arguments."
        raise UnexpectedCallError(self.failure)

    def verify(self, result: SimulationResult) -> None:
        # The runtime translates ordinary execution errors into failed tasks.
        # Keep test configuration errors distinct from intentional tool failures.
        if self.failure:
            raise UnexpectedCallError(self.failure, result=result)
        for event in result.report.events:
            if event.type != "action.rejected":
                continue
            data = event.payload.get("metadata", event.payload)
            # Direct task validation has no LLM phase or action descriptor.
            validation = data.get("phase") == "validation" or ("phase" not in data and "action" not in data)
            if validation and data.get("rejection", {}).get("code") in {
                "unknown_tool",
                "unknown_agent",
                "unknown_delegated_tool",
                "delegation_unavailable",
            }:
                target = data.get("tool") or data.get("agent")
                raise UnexpectedCallError(f"Unexpected request for {target!r}", result=result)
        if result.status == "completed" and self.records is not None and self.index < len(self.records):
            raise UnexpectedCallError(
                f"Consumed {self.index} of {len(self.records)} recorded tool calls", result=result
            )


class _FixtureTool:
    """Expose the real declaration and validation without a live executor."""

    _protolink_validates_args = True

    def __init__(self, tool: BaseTool, agent: str, fixtures: _Fixtures):
        self.name = tool.name
        self.description = tool.description
        self.input_schema = deepcopy(tool.input_schema)
        self.output_schema = deepcopy(tool.output_schema)
        self.tags = deepcopy(tool.tags)
        self.examples = deepcopy(getattr(tool, "examples", None))
        self.capabilities = getattr(tool, "capabilities", None)
        self._protolink_ephemeral_result = getattr(tool, "_protolink_ephemeral_result", False)
        self._protolink_knowledge_name = getattr(tool, "_protolink_knowledge_name", None)
        self._tool, self._agent, self._fixtures = tool, agent, fixtures

    def validate_args(self, arguments: dict[str, Any] | None) -> dict[str, Any]:
        return LLM._validate_tool_arguments(self._tool, arguments)

    async def __call__(self, **arguments: Any) -> Any:
        result = self._fixtures.dispatch(self._agent, self.name, arguments)
        if getattr(self._tool, "validate_output", False):
            assert isinstance(self.output_schema, dict)
            return validate_tool_output(self.name, result, self.output_schema)
        return result


class _Peer(Agent):
    """The normal parent supervisor owns every child call, even offline."""

    _default_inference_support = True

    def __init__(self, name: str, source: Agent | None, fixtures: _Fixtures):
        super().__init__(
            card=deepcopy(source.card) if source else None,
            name=None if source else name,
            skills="fixed",
            policy=source.action_authorizer.policy if source else None,
            approval_handler=fixtures.decide
            if fixtures.approvals
            else (source.action_authorizer.approval_handler if source else None),
            verbosity=0,
        )
        self.fixtures = fixtures
        if source:
            self.add_tools(_FixtureTool(tool, name, fixtures) for tool in source.tools.values())

    async def handle_task(self, task: Task) -> Task:
        item = task.get_last_item()
        if item and len(item.parts) == 1 and item.parts[0].type == "infer":
            task.begin()
            prompt = item.parts[0].content["prompt"]
            answer = self.fixtures.dispatch(self.card.name, None, {"prompt": prompt})
            task.add_message(Message(role="agent", parts=[Part.infer_output(content=answer)]))
            return task.update_state(TaskState.COMPLETED)
        return await super().handle_task(task)


def _no_retrieval(*args: Any, **kwargs: Any) -> Any:
    raise ValueError("Simulation supports model-selected knowledge tools only (retrieval='auto')")


class Simulation:
    """Exercise an Agent's decisions with strict local tool and peer fixtures.

    Each run builds a fresh, stateless Agent. The configured model still runs.
    Pass script=[tool_call(...), "done"] for a fully scripted model. No tool body, action
    builder, child implementation, transport, registry or persistence is copied.
    Validators, declared capabilities, policy, approvals and hooks stay active.
    """

    def __init__(
        self,
        agent: Agent,
        *,
        llm: LLM | str | None = None,
        script: Sequence[ToolCallAction | AgentCallAction | str] | None = None,
        fixtures: list[dict[str, Any]] | None = None,
    ):
        if not isinstance(agent, Agent):
            raise TypeError("Simulation requires an Agent")
        if any(
            getattr(type(agent), method) is not getattr(Agent, method)
            for method in ("handle_task", "handle_task_streaming", "_execute_task_impl", "_handle_task_streaming_impl")
        ):
            raise ValueError("Simulation uses the standard Agent task handlers")
        if agent.retrieval != "auto":
            raise ValueError("Simulation supports model-selected knowledge tools only (retrieval='auto')")
        if script is not None and llm is not None:
            raise ValueError("Choose either script or llm for a simulation")
        self._agent = agent
        self._llm = _script_model(script) if script is not None else llm
        self._approvals: dict[tuple[str, str], bool] = {}
        self._responses: dict[tuple[str, str | None], list[_Response]] = {}
        self._records = None if fixtures is None else [_Recording.model_validate(item) for item in fixtures]
        for record in self._records or ():
            self._require_tool(record.agent, record.tool)
        self.sync = _SyncSimulation(self)

    def _require_tool(self, agent: str, name: str) -> None:
        source = self._agent if agent == self._agent.card.name else self._agent.subagents.get(agent)
        if source is None or name not in source.tools:
            raise ValueError(f"No registered tool {name!r} on agent {agent!r}")
        if isinstance(source.tools[name], WorkerTool):
            raise ValueError("Mock the worker's underlying agent or tool instead of its facade")

    def _add(
        self, agent: str, tool: str | None, args: dict[str, Any] | None, returns: Any, raises: Exception | None
    ) -> Self:
        if (returns is _UNSET) == (raises is None):
            raise ValueError("Supply exactly one of returns or raises")
        if raises is not None and not isinstance(raises, Exception):
            raise TypeError("raises must be an exception instance")
        if args is not None and not isinstance(args, dict):
            raise TypeError("args must be a dictionary")
        choices = self._responses.get((agent, tool), [])
        if any(_matches(choice.arguments, args) for choice in choices):
            raise ValueError("Duplicate fixture for the same target and arguments")
        choice = _Response(deepcopy(args), deepcopy(returns), raises)
        # Exact argument fixtures always take precedence over a default.
        self._responses[agent, tool] = [*choices, choice] if args is None else [choice, *choices]
        return self

    def mock_tool(
        self,
        name: str,
        *,
        returns: Any = _UNSET,
        raises: Exception | None = None,
        args: dict[str, Any] | None = None,
        agent: str | None = None,
    ) -> Self:
        """Stub a registered tool, optionally for exact validated arguments or a local child."""
        if self._records is not None:
            raise ValueError("Choose recorded fixtures or mock_tool for tool responses")
        owner = self._agent.card.name if agent is None else agent
        self._require_tool(owner, name)
        return self._add(owner, name, args, returns, raises)

    def mock_approval(self, name: str, *, approved: bool, agent: str | None = None) -> Self:
        """Replace approval handlers with strict decisions for named actions.

        This never changes policy. Once configured, every requested approval
        in the run must have an explicit decision, including child requests.
        """
        owner = self._agent.card.name if agent is None else agent
        if owner != self._agent.card.name and owner not in self._agent.subagents:
            raise ValueError(f"Unknown approval owner {owner!r}")
        if not isinstance(name, str) or not name.strip() or not isinstance(approved, bool):
            raise ValueError("An approval requires an action name and a boolean decision")
        if (owner, name) in self._approvals:
            raise ValueError(f"Duplicate approval for {owner}.{name}")
        self._approvals[owner, name] = approved
        return self

    def mock_agent(
        self, name: str, *, returns: Any = _UNSET, raises: Exception | None = None, prompt: str | None = None
    ) -> Self:
        """Stub delegated inference for a child or advertise a named local stand-in."""
        if (
            not isinstance(name, str)
            or not name.strip()
            or "://" in name
            or name.casefold() == self._agent.card.name.casefold()
        ):
            raise ValueError("Use a nonblank peer name distinct from the caller")
        if returns is not _UNSET and not isinstance(returns, str | dict):
            raise TypeError("Agent inference returns text or a dictionary")
        child = self._agent.subagents.get(name)
        if child and child.card.capabilities.supports_inference is False:
            raise ValueError(f"Agent {name!r} does not support inference")
        return self._add(name, None, None if prompt is None else {"prompt": prompt}, returns, raises)

    def _build(self, fixtures: _Fixtures) -> Agent:
        source = self._agent
        peers: dict[str, Agent | None] = dict(source.subagents)
        for name, tool in fixtures.responses:
            if tool is None:
                peers.setdefault(name, None)
        model = self._llm if self._llm is not None else source.llm

        async def scoped_model() -> LLM | str:
            # Keep the adapter's history, prompt and scripted response cursor
            # local without cloning a provider's transport or probing it again.
            assert model is not None
            return copy(model)

        agent = Agent(
            card=deepcopy(source.card),
            skills="fixed",
            llm_factory=source.llm_factory if model is None else scoped_model,
            system_prompt=source._system_prompt,
            override_system_prompt=source.override_system_prompt,
            context_policy=source.context_policy,
            hooks=source.hooks,
            policy=source.action_authorizer.policy,
            approval_handler=fixtures.decide if fixtures.approvals else source.action_authorizer.approval_handler,
            subagents=[_Peer(name, peer, fixtures) for name, peer in peers.items()],
            subagent_limits=source.subagent_limits,
            expose_tool_results=source.expose_tool_results,
            verbosity=0,
        )
        # The engine uses knowledge names to omit private passages from events.
        # Never attach the application's retriever, even for an explicit Task.
        agent.knowledge = {name: Knowledge(_no_retrieval, name=name) for name in source.knowledge}
        for tool in source.tools.values():
            if isinstance(tool, WorkerTool):
                # Rebuilding an alias by name alone would silently redirect a
                # stale binding to a replacement worker.
                tool.require_parent(source)
                agent.add_worker_tool(
                    tool.worker_name, name=tool.name, tool=tool.tool_name, description=tool.description
                )
            else:
                agent.add_tool(_FixtureTool(tool, source.card.name, fixtures))
        return agent

    async def run(
        self, prompt: str | Task, *, budget: RunBudget | None = None, context: RunContext | None = None
    ) -> SimulationResult:
        """Run one prompt or copied task. Unexpected calls always fail the test."""
        if not isinstance(prompt, str | Task):
            raise TypeError("Simulation.run requires a prompt or Task")
        task = Task.create_infer(prompt) if isinstance(prompt, str) else deepcopy(prompt)
        if task.state != TaskState.SUBMITTED:
            raise ValueError("Simulation requires a fresh submitted task")
        fixtures = _Fixtures(self)
        agent = self._build(fixtures)
        task.metadata["simulation"] = True
        handle = agent.start_run(task, budget=budget, context=context)
        try:
            result = await handle.result()
        except asyncio.CancelledError:
            await handle.cancel("Simulation canceled")
            await handle.result()
            raise
        metadata = {**result.report.metadata, "simulation": {"agent": agent.card.name}}
        report = replace(result.report, metadata=metadata)
        simulation = SimulationResult(
            result.status, result.task, result.output, report, result.error, tuple(fixtures.calls)
        )
        fixtures.verify(simulation)
        return simulation


class _SyncSimulation:
    def __init__(self, simulation: Simulation):
        self._simulation = simulation

    def run(
        self, prompt: str | Task, *, budget: RunBudget | None = None, context: RunContext | None = None
    ) -> SimulationResult:
        """Blocking equivalent of Simulation.run for scripts and synchronous tests."""
        return _run_sync_for("simulation", self._simulation.run, prompt, budget=budget, context=context)
