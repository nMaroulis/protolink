"""A swarm uses native delegated runs, including their controls and receipts."""

from __future__ import annotations

import asyncio

import pytest

from protolink import (
    ActionDeniedError,
    Agent,
    AgentGroup,
    BudgetExceededError,
    CapabilityPolicy,
    CheckpointMismatchError,
    Part,
    RunBudget,
    RunContext,
    RunInterrupted,
    SharedMemory,
    SubagentLimits,
    Swarm,
    Task,
    TaskState,
    Tool,
    current_request_context,
    request_context,
)
from protolink.llms import MockLLM
from protolink.storage import SQLiteStorage
from protolink.tools import ask_user_tool

pytestmark = pytest.mark.asyncio


def _ask(agent):
    return {"type": "agent_call", "agent": agent, "action": "infer", "prompt": "check the result"}


def _calculate():
    return {"type": "agent_call", "agent": "worker", "action": "tool_call", "tool": "double", "args": {"n": "21"}}


def _agent(name, *turns, **options):
    return Agent(name=name, llm=MockLLM(sequential_responses=list(turns)), verbosity=0, **options)


async def test_two_hop_tool_dispatch_keeps_native_evidence_and_private_request_boundaries():
    observed = []

    def double(n: int) -> int:
        observed.append(dict(current_request_context()))
        return n * 2

    worker = Agent(name="worker", tools=[double], expose_tool_results=True, verbosity=0)
    reviewer = _agent("reviewer", _calculate(), "verified")
    lead = _agent("lead", _ask("reviewer"), "approved")
    swarm = Swarm([worker, lead, reviewer], leader="lead", routes={"lead": ["reviewer"], "reviewer": ["worker"]})
    context = RunContext(trace_id="check-42")
    with request_context({"workspace": "public", "private": "lead only"}, inherit=["workspace"]):
        run = swarm.start_run(Task.create_infer("review"), context=context)

    result = await run.result()
    assert result.status == "completed" and result.output == "approved"
    assert observed == [{"workspace": "public"}]
    assert run.context.run_id == context.run_id and run.context.trace_id == "check-42"
    assert context.agent_chain == []
    events = [event async for event in run.events()]
    first, second = [event for event in events if event.payload.get("llm_event_type") == "agent_call_start"]
    assert (first.agent_name, second.agent_name) == ("lead", "reviewer")
    assert first.action_id and second.action_id
    assert second.parent_action_id == first.action_id
    (receipt,) = result.tool_evidence
    assert receipt.agent_name == "worker" and receipt.tool_name == "double"
    assert receipt.arguments == {"n": 21} and receipt.result == 42
    assert receipt.parent_action_id == second.action_id
    assert len({first.run_id, second.run_id, receipt.run_id}) == 3
    assert [event.task_id for event in events if event.final and event.type == "task.status"] == [run.task.id]


async def test_model_can_correct_an_unrouted_target_and_an_ancestor_cycle():
    seen = []

    def double(n: int) -> int:
        seen.append(n)
        return n * 2

    lead = _agent("lead", _calculate(), _ask("reviewer"), "approved")
    reviewer = _agent("reviewer", _ask("lead"), _calculate(), "verified")
    worker = Agent(name="worker", tools=[double], verbosity=0)
    swarm = Swarm([lead, reviewer, worker], routes={"lead": ["reviewer"], "reviewer": ["lead", "worker"]})
    result = await swarm.start_run("review").result()
    assert result.status == "completed"
    assert seen == [21]
    rejected = [
        (event.agent_name, event.payload["rejection"]["code"])
        for event in result.report.events
        if event.payload.get("llm_event_type") == "agent_call_rejected"
    ]
    assert rejected == [("lead", "unknown_agent"), ("reviewer", "delegation_cycle")]


@pytest.mark.parametrize(
    ("control", "error", "reason"),
    [
        ("policy", ActionDeniedError, "test.write"),
        ("budget", BudgetExceededError, "max_llm_calls"),
        ("children", RuntimeError, "count"),
    ],
)
async def test_ancestor_controls_block_work_before_effects(control, error, reason):
    calls = []

    def double(n: int) -> int:
        calls.append(n)
        return n * 2

    policy = CapabilityPolicy({"test.write": "deny"}) if control == "policy" else None
    budget = RunBudget(max_llm_calls=1) if control == "budget" else None
    limits = SubagentLimits(max_children=1, max_depth=3) if control == "children" else None
    lead = _agent("lead", _ask("reviewer"), "approved", policy=policy)
    reviewer = _agent("reviewer", _calculate(), "reviewed")
    worker = Agent(name="worker", tools=[Tool.from_callable(double, capabilities=["test.write"])], verbosity=0)
    swarm = Swarm([lead, reviewer, worker], limits=limits)
    with pytest.raises(error, match=reason):
        await swarm.invoke("review", budget=budget)
    assert not calls


async def test_concurrent_swarms_sharing_a_member_keep_their_own_catalogs():
    ready = asyncio.Barrier(3)

    class InspectCatalog(MockLLM):
        async def infer(self, *, agent_cards, **kwargs):
            return Part.infer_output(content=",".join(sorted(card.name for card in agent_cards or [])) or "alone")

    class SharedAgent(Agent):
        async def handle_task(self, task):
            # Hold all three scopes open while each builds its inference catalog.
            await ready.wait()
            return await super().handle_task(task)

    shared = SharedAgent(name="shared", llm=InspectCatalog(), verbosity=0)
    alpha = Swarm([shared, _agent("alpha", "done")])
    beta = Swarm([_agent("beta", "done"), shared])
    async with asyncio.timeout(3):
        first, second, direct = await asyncio.gather(
            alpha.invoke("one"), beta.run_task(Task.create_infer("two"), agent="shared"), shared.invoke("three")
        )
    assert (first, second.get_output(), direct) == ("alpha", "beta", "alone")
    assert not shared.subagents


async def test_private_worker_alias_stays_bound_without_publishing_a_swarm_member():
    def double(n: int) -> int:
        return n * 2

    private = Agent(name="private", tools=[double], verbosity=0)
    lead = _agent("lead", _ask("reviewer"), "approved", subagents=[private])
    lead.add_worker_tool("private", tool="double", name="calculate")
    reviewer = _agent("reviewer", "verified")
    swarm = Swarm([lead, reviewer])
    assert [card.name for card in await swarm.discover(agent="reviewer")] == ["lead"]
    task = await swarm.run_task(Task.create_tool_call("calculate", {"n": 21}))
    assert task.raise_for_status().get_output() == 42
    assert [child["agent"] for child in task.metadata["subagent_runs"]] == ["private"]
    assert await swarm.invoke("review") == "approved"
    assert lead.subagents == {"private": private}
    assert await lead.call_tool("calculate", n=4) == 8


async def test_group_handle_keeps_its_swarm_after_unbinding_and_drains_spawned_work():
    started, stopped = asyncio.Event(), asyncio.Event()

    class WaitingAgent(Agent):
        async def handle_task(self, task):
            task.begin()
            if self.card.name == "lead":
                await asyncio.Event().wait()
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    lead, worker = (WaitingAgent(name=name, verbosity=0) for name in ("lead", "worker"))
    swarm = Swarm([lead, worker])
    async with asyncio.timeout(3), AgentGroup([lead, worker]) as group:
        with swarm.bind():
            handle = group.run("lead", Task.create_infer("start"))
        child = await handle.spawn("worker", "wait for cancellation")
        await started.wait()
        await handle.cancel("stop the swarm")
        assert (await handle.result()).status == "canceled"
        assert child.task.state is TaskState.CANCELED
        assert stopped.is_set()


async def test_checkpoint_resume_requires_matching_routes_and_reuses_the_original_child(tmp_path):
    def make_team():
        lead = _agent("lead", _ask("worker"), "approved", durability=tmp_path / "runs.db")
        worker = _agent(
            "worker",
            {"type": "tool_call", "tool": "ask_user", "args": {"question": "Format?"}},
            "done",
            tools=[ask_user_tool()],
        )
        return lead, Swarm([lead, worker])

    _, swarm = make_team()
    with pytest.raises(RunInterrupted) as interrupted:
        await swarm.invoke("review")
    pause = interrupted.value
    lead, restarted = make_team()
    with pytest.raises(CheckpointMismatchError):
        await lead.resume_task(pause.run_id)
    with restarted.bind():
        task = await lead.resume_task(pause.run_id, request_id=pause.interruption.request_id, answer="CSV")
    assert task.state is TaskState.COMPLETED
    assert task.get_output() == "approved"
    assert [run["run_id"] for run in task.metadata["subagent_runs"]] == [pause.interruption.run_id]


async def test_durable_broadcast_restores_workspace_across_restart(tmp_path):
    def build(*responses):
        lead = _agent("lead", *responses, durability=tmp_path / "runs.db", tools=[ask_user_tool()])
        return lead, Swarm([lead], memory=SharedMemory(SQLiteStorage(str(tmp_path / "findings.db"))))

    _, team = build({"type": "tool_call", "tool": "ask_user", "args": {"question": "Scope?"}})
    paused = (await team.broadcast("review", session_id="batch"))["lead"].task
    assert paused.state is TaskState.INPUT_REQUIRED
    lead, resumed = build(
        {"type": "tool_call", "tool": "swarm_publish", "args": {"key": "result", "value": 42}}, "complete"
    )
    with resumed.bind():
        task = await lead.resume_task(
            RunContext.from_task(paused).run_id, request_id=paused.metadata["interruption"]["request_id"], answer="ok"
        )
    assert task.get_output() == "complete"
    assert resumed.memory.scope("batch").read("result").value == 42


async def test_finished_handle_cannot_spawn_on_a_later_run_with_the_same_task_id():
    started, finish = asyncio.Event(), asyncio.Event()

    class Lead(Agent):
        async def handle_task(self, task):
            if task.get_last_part_content()["prompt"] == "second":
                started.set()
                await finish.wait()
            return task.complete("done")

    lead = Lead(name="lead", verbosity=0)
    first = Swarm([lead, _agent("first", "ok")]).start_run("first")
    assert (await first.result()).status == "completed"
    task = Task.create_infer("second")
    task.id = first.task.id
    second = Swarm([lead, _agent("second", "ok")]).start_run(task)
    async with asyncio.timeout(3):
        try:
            await started.wait()
            with pytest.raises(RuntimeError, match="not running"):
                await first.spawn("second", "wrong owner")
            assert not task.metadata.get("subagent_runs")
            assert (await (await second.spawn("second", "right owner")).result()).get_output() == "ok"
        finally:
            finish.set()
            await second.result()


async def test_spawn_authorizes_under_the_owning_request():
    observed, finish = [], asyncio.Event()

    class Lead(Agent):
        async def handle_task(self, task):
            await finish.wait()
            return task.complete("done")

        async def authorize_action(self, action, context=None):
            observed.append(current_request_context()["workspace"])
            return await super().authorize_action(action, context)

    team = Swarm([Lead(name="lead", verbosity=0), _agent("worker", "done")])
    async with asyncio.timeout(3):
        with request_context({"workspace": "owner"}):
            handle = team.start_run("start")
        try:
            with request_context({"workspace": "caller"}):
                child = await handle.spawn("worker", "review")
                assert (await child.result()).get_output() == "done"
                assert current_request_context()["workspace"] == "caller"
            assert observed == ["owner"]
        finally:
            finish.set()
            await handle.result()


async def test_spawn_approval_cannot_outlive_parent():
    approving, finish, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Lead(Agent):
        async def handle_task(self, task):
            await finish.wait()
            return task.complete("done")

        async def authorize_action(self, action, context=None):
            approving.set()
            await release.wait()
            return await super().authorize_action(action, context)

    team = Swarm([Lead(name="lead", verbosity=0), _agent("worker", "unexpected")])
    async with asyncio.timeout(3):
        handle = team.start_run("start")
        pending = asyncio.create_task(handle.spawn("worker", "late"))
        await approving.wait()
        finish.set()
        assert (await handle.result()).status == "completed"
        release.set()
        with pytest.raises(RuntimeError, match="parent run has ended"):
            await pending
        assert not handle.task.metadata.get("subagent_runs")
