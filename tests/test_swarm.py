"""Public swarm shortcuts, routing boundaries and bounded parallel work."""

from __future__ import annotations

import asyncio
import json

import pytest
from pydantic import BaseModel

from protolink import Agent, AgentGroup, RunBudget, RunContext, SubagentLimits, Swarm, Task
from protolink.llms import MockLLM


def member(name, answer="ok", **options):
    return Agent(name=name, llm=MockLLM(default_response=answer), verbosity=0, **options)


def test_progress_from_roles_to_individual_agents_without_rewiring():
    class Estimate(BaseModel):
        count: int

    def stock(item: str) -> int:
        return 0

    warehouse = Agent(name="warehouse", tools=[stock], verbosity=0)
    warehouse.card.tags.append("inventory")
    reviewer = member("reviewer", '{"count": 0}')
    team = Swarm(
        {"lead": "Coordinate the review.", "copy": "Edit.", "reviewer": reviewer, "warehouse": warehouse},
        llm="mock",
    )
    assert team.leader == "lead"
    assert team.agents["lead"].llm is not team.agents["copy"].llm
    assert team.agents["lead"].card.description == "Coordinate the review."
    assert team.agents["reviewer"] is reviewer
    assert team.sync.invoke("Go") == "Unprocessed generic mock response"
    assert "Coordinate the review." in team.agents["lead"].llm.system_prompt
    assert team.sync.invoke_typed("Count", Estimate, agent="reviewer") == Estimate(count=0)
    task = team.sync.run_task(Task.create_tool_call("stock", {"item": "mug"}), agent="warehouse")
    assert task.raise_for_status().get_output() == 0
    assert list(team.sync.broadcast("Compare")) == ["lead", "copy", "reviewer"]
    with pytest.raises(TypeError):
        team.agents["other"] = reviewer
    (card,) = team.sync.discover(agent="lead", skill="stock", tag="inventory")
    card.tags.clear()
    card.skills[0].input_schema.clear()
    assert warehouse.card.tags == ["inventory"]
    assert warehouse.card.skills[0].input_schema
    assert team.sync.discover(agent="warehouse", skill="stock") == []
    assert not reviewer.subagents and not warehouse.subagents


@pytest.mark.parametrize(
    ("members", "options", "error"),
    [
        ([], {}, "at least one"),
        (["lead"], {}, "Agent"),
        ({"lead": "Run"}, {}, "llm"),
        ({"lead": "  "}, {"llm": "mock"}, "role"),
        ({"name": member("other")}, {}, "match"),
        ([member("A"), member("a")], {}, "Duplicate"),
        ([member("lead")], {"leader": "absent"}, "Unknown"),
        ([member("lead")], {"routes": {"absent": []}}, "Unknown"),
        ([member("lead")], {"routes": {"lead": ["lead"]}}, "Self"),
        ([member("lead")], {"routes": {"lead": ["absent"]}}, "Unknown"),
        ([member("lead")], {"routes": {"lead": "abc"}}, "collection"),
        ([member("lead")], {"remote": ["other"]}, "registry"),
        ([member("lead", subagents=[member("worker")]), member("worker")], {}, "conflicts"),
    ],
)
def test_invalid_team_is_rejected_at_construction(members, options, error):
    with pytest.raises((TypeError, ValueError), match=error):
        Swarm(members, **options)


def test_routes_are_frozen_and_respect_delegation_capability():
    lead, reviewer, warehouse = member("lead"), member("reviewer"), member("warehouse")
    warehouse.card.capabilities.delegation = False
    routes = {"lead": ["reviewer"]}
    swarm = Swarm([lead, reviewer, warehouse], routes=routes)
    routes["lead"].append("warehouse")
    assert [card.name for card in swarm.sync.discover(agent="lead")] == ["reviewer"]
    assert not swarm.sync.discover(agent="reviewer")
    assert not Swarm([warehouse, lead]).sync.discover(agent="warehouse")
    with pytest.raises(ValueError, match="disabled"):
        Swarm([lead, warehouse], routes={"warehouse": ["lead"]})


@pytest.mark.asyncio
async def test_sync_api_explains_how_to_switch_to_async():
    team = Swarm([member("lead")])
    with pytest.raises(RuntimeError, match=r"Use await swarm\.invoke"):
        team.sync.invoke("hello")
    assert await team.invoke("hello") == "ok"


@pytest.mark.asyncio
async def test_nested_bindings_and_concurrent_mock_prompts_stay_local():
    barrier = asyncio.Barrier(2)

    async def synchronize(request):
        await barrier.wait()

    def catalog(history, system):
        return ",".join(name for name in ("alpha", "beta") if f'"name": "{name}"' in system)

    lead = Agent(name="lead", llm=MockLLM(response_callback=catalog), hooks=[synchronize], verbosity=0)
    alpha, beta = (Swarm([lead, member(name)]) for name in ("alpha", "beta"))
    with alpha.bind():
        with beta.bind():
            first = lead.start_run("first")
        second = lead.start_run("second")
    async with asyncio.timeout(3):
        assert (await first.result()).output == "beta"
        assert (await second.result()).output == "alpha"


@pytest.mark.asyncio
async def test_broadcast_bounds_work_preserves_order_and_keeps_failures():
    started = []
    first_two = asyncio.Event()
    release = asyncio.Event()

    async def pause(request):
        name = request.context.agent_chain[-1]
        started.append(name)
        if len(started) == 2:
            first_two.set()
        if name == "broken":
            await release.wait()
            raise ValueError("unavailable")
        if name == "last":
            await release.wait()

    team = Swarm([member(name, name, hooks=[pause]) for name in ("first", "broken", "last")], routes={})
    async with asyncio.timeout(3):
        pending = asyncio.create_task(
            team.broadcast(
                "Compare", agents=["last", "broken", "first"], max_concurrency=2, budget=RunBudget(max_llm_calls=1)
            )
        )
        await first_two.wait()
        assert set(started) == {"last", "broken"}
        release.set()
        answers = await pending
    assert list(answers) == ["last", "broken", "first"]
    assert [result.status for result in answers.values()] == ["completed", "failed", "completed"]
    assert answers["last"].output == "last" and answers["first"].output == "first"
    assert "unavailable" in answers["broken"].error["message"]
    contexts = [RunContext.from_task(result.task) for result in answers.values()]
    assert len({context.run_id for context in contexts}) == 3
    assert len({context.session_id for context in contexts}) == 3


@pytest.mark.asyncio
async def test_broadcast_validates_whole_selection_before_any_effects():
    calls = []

    def observe(request):
        calls.append(request.context.run_id)

    team = Swarm([member("lead", hooks=[observe]), Agent(name="tools", verbosity=0)])
    for targets in ([], ["lead", "absent"], ["lead", "lead"], ["lead", "tools"]):
        with pytest.raises(ValueError):
            await team.broadcast("Go", agents=targets)
    for limit in (True, 0, -1, 1.5):
        with pytest.raises(ValueError, match="max_concurrency"):
            await team.broadcast("Go", max_concurrency=limit)
    assert not calls


@pytest.mark.asyncio
async def test_canceling_a_broadcast_drains_active_members_and_skips_waiters():
    entered, exited = asyncio.Event(), asyncio.Event()
    calls = []

    async def wait(request):
        calls.append(request.context.agent_chain[-1])
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            exited.set()

    team = Swarm([member(name, hooks=[wait]) for name in ("one", "two")])
    async with asyncio.timeout(3):
        work = asyncio.create_task(team.broadcast("Wait", max_concurrency=1))
        await entered.wait()
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
    assert exited.is_set()
    assert calls == ["one"]
    assert all(not agent.active_task_ids for agent in team.agents.values())


@pytest.mark.asyncio
async def test_supervision_tools_are_scoped_and_can_wait_for_a_peer():
    def model(history, system):
        last = history.messages[-1]
        if last["role"] == "user":
            return {"type": "tool_call", "tool": "spawn_subagent", "args": {"agent": "peer", "prompt": "go"}}
        result = json.loads(last["content"])["result"]
        if "output" in result:
            return result["output"]
        return {"type": "tool_call", "tool": "wait_subagent", "args": {"child_id": result["child_id"]}}

    lead = Agent(name="lead", llm=MockLLM(response_callback=model), verbosity=0)
    team = Swarm([lead, member("peer", "finished")], limits=SubagentLimits(background=True))
    assert await team.invoke("start") == "finished"
    assert not lead.tools and not lead.card.skills


@pytest.mark.asyncio
async def test_idempotent_submission_does_not_cross_swarm_boundaries():
    lead = member("lead")
    one = Swarm([lead, member("one")])
    two = Swarm([lead, member("two")])
    async with AgentGroup([lead]) as group:
        with one.bind():
            handle = group.run("lead", Task.create_infer("go"), request_id="same")
            assert group.run("lead", Task.create_infer("go"), request_id="same") is handle
        with two.bind(), pytest.raises(ValueError, match="different input"):
            group.run("lead", Task.create_infer("go"), request_id="same")
        assert (await handle.result()).status == "completed"


def test_swarm_override_hides_and_blocks_existing_background_tools():
    lead = Agent(
        name="lead",
        subagent_limits=SubagentLimits(background=True),
        llm=MockLLM(
            sequential_responses=[
                {"type": "tool_call", "tool": "spawn_subagent", "args": {"agent": "peer", "prompt": "go"}},
                "stopped",
            ]
        ),
        verbosity=0,
    )
    team = Swarm([lead, member("peer")], limits=SubagentLimits(background=False))
    result = team.sync.run_task(Task.create_infer("go"))
    assert not result.metadata.get("subagent_runs")
    assert result.get_output() == "stopped"
    assert "spawn_subagent" not in lead.llm.system_prompt
    assert "spawn_subagent" in lead.tools
    assert not team.sync.discover(skill="spawn_subagent")
    direct = team.sync.run_task(Task.create_tool_call("spawn_subagent", {"agent": "peer", "prompt": "go"}))
    assert not direct.metadata.get("subagent_runs")
    assert direct.get_last_part().as_tool_output().error["code"] == "unknown_tool"


@pytest.mark.parametrize("explicit", [True, False])
def test_config_round_trip_preserves_explicit_and_default_swarm_depth(*, explicit):
    configuration = {"subagent_limits": SubagentLimits(max_depth=1)} if explicit else {"subagents": [member("private")]}
    lead = Agent(name="lead", verbosity=0, **configuration)
    restored = Agent.from_dict(lead.to_dict(), subagents=list(lead.subagents.values()))
    restored.llm = MockLLM(
        sequential_responses=[{"type": "agent_call", "agent": "middle", "action": "infer", "prompt": "go"}, "complete"]
    )
    middle = Agent(
        name="middle",
        verbosity=0,
        llm=MockLLM(
            sequential_responses=[{"type": "agent_call", "agent": "end", "action": "infer", "prompt": "go"}, "middle"]
        ),
    )
    team = Swarm([restored, middle, member("end")])
    if explicit:
        with pytest.raises(RuntimeError, match="depth"):
            team.sync.invoke("go")
    else:
        assert team.sync.invoke("go") == "complete"


@pytest.mark.asyncio
async def test_custom_handler_is_honored_in_a_broadcast_without_outgoing_routes():
    class Reviewer(Agent):
        async def handle_task(self, task):
            return task.complete("reviewed")

    team = Swarm([Reviewer(name="reviewer", verbosity=0)], routes={})
    assert await team.invoke("Check") == "reviewed"
    result = (await team.broadcast("Check"))["reviewer"]
    assert result.status == "completed" and result.output == "reviewed"
