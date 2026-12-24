"""Scheduled consultations stay inside ordinary runs and fail closed on invalid reviews."""

import asyncio
import json

import pytest

from protolink import (
    ActionDeniedError,
    Agent,
    BudgetExceededError,
    CapabilityPolicy,
    Competitive,
    Cooperative,
    ParallelStrategy,
    Reviewer,
    RunBudget,
    SubagentLimits,
    Swarm,
    SwarmBudget,
    Task,
    VerificationError,
)
from protolink.llms import MockLLM


def member(name, *turns, **options):
    return Agent(name=name, llm=MockLLM(sequential_responses=list(turns)), verbosity=0, **options)


def capture(name, requests, answer="ok"):
    def record(history, _system):
        message = history.messages[-1]["content"]
        requests.append(message)
        return answer

    return Agent(name=name, llm=MockLLM(response_callback=record), verbosity=0)


def data(prompt):
    return json.loads(prompt.splitlines()[-1])


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"strategy": "mystery"}, "Unknown strategy"),
        ({"strategy": "parallel", "routes": {}}, "reachable"),
        ({"strategy": ParallelStrategy(workers=("hidden",))}, "reachable"),
        ({"strategy": "competitive", "routes": {"lead": ["alpha"]}}, "two"),
        ({"strategy": Reviewer(author="alpha", reviewer="alpha")}, "distinct"),
        ({"strategy": Cooperative(require_verification=True, verifier="missing")}, "verification"),
        ({"strategy": "parallel", "limits": SubagentLimits(max_children=1)}, "max_children"),
        ({"memory": "global"}, "memory"),
        ({"tasks": "enabled"}, "tasks"),
        ({"budget": RunBudget()}, "SwarmBudget"),
    ],
)
def test_invalid_plan_rejected_before_work(kwargs, reason):
    with pytest.raises((ValueError, TypeError), match=reason):
        Swarm([member("lead"), member("alpha"), member("beta")], **kwargs)


def test_strategy_configuration_validation():
    with pytest.raises(ValueError, match="max_rounds"):
        Cooperative(max_rounds=True)
    with pytest.raises(ValueError, match="require_verification"):
        Cooperative(verifier="missing")
    with pytest.raises(ValueError, match="distinct"):
        Competitive(workers=("one", "one"))
    with pytest.raises(TypeError, match="collection"):
        ParallelStrategy(workers="missing")
    with pytest.raises(ValueError, match="criteria"):
        Competitive(criteria="  ")


@pytest.mark.asyncio
async def test_parallel_slots_native_events_and_target_selection():
    requests = []
    barrier = asyncio.Barrier(2)

    class Specialist(Agent):
        async def handle_task(self, task):
            await barrier.wait()
            return await super().handle_task(task)

    peers = [Specialist(name=name, llm=MockLLM(default_response=name), verbosity=0) for name in ("beta", "alpha")]
    team = Swarm(
        [capture("lead", requests), *peers, member("hidden", "unused"), Agent(name="tools", verbosity=0)],
        strategy="parallel",
        routes={"lead": ["alpha", "beta", "tools"]},
        budget=SwarmBudget(max_concurrency=2),
    )
    async with asyncio.timeout(3):
        handle = team.start_run("Summarize")
        result = await handle.result()
    assert result.status == "completed" and result.output == "ok"
    assert list(data(requests[0]).items()) == [("alpha", "alpha"), ("beta", "beta")]
    events = [event for event in result.report.events if event.payload.get("llm_event_type") == "agent_call_start"]
    assert {event.payload["metadata"]["agent"] for event in events} == {"alpha", "beta"}
    assert {event.action_id for event in events} == {
        item["action_id"] for item in result.task.metadata["subagent_runs"]
    }
    assert await team.invoke("Check one", agent="hidden") == "unused"
    # Independent broadcast to a leader bypasses scheduled child steps.
    assert (await team.broadcast("Independent", agents=["lead"]))["lead"].status == "completed"
    assert requests[1] == "Independent"


@pytest.mark.parametrize("replan", [True, False])
def test_cooperation_replans_only_on_published_discoveries_and_verifies(replan):
    requests, reviews = [], []
    publish = {"type": "tool_call", "tool": "swarm_publish", "args": {"key": "cause", "value": "billing"}}
    team = Swarm(
        [
            capture("lead", requests),
            member("billing", publish, "retries"),
            member("product", "ambiguous", publish, "still active"),
            capture("verifier", reviews, {"approved": True, "feedback": "confirmed"}),
        ],
        strategy=Cooperative(max_rounds=4, require_verification=True, replan_on_discovery=replan),
    )
    with team.bind() as tracker:
        assert tracker is None
        assert team.sync.invoke("Investigate", session_id="case") == "ok"
    expected = [{"billing": "retries", "product": "ambiguous"}]
    if replan:
        expected.append({"product": "still active"})
    assert data(reviews[0]) == {"rounds": expected}
    assert data(requests[0]) == {"rounds": expected, "verification": {"approved": True, "feedback": "confirmed"}}
    assert team.memory.scope("case").read("cause").version == len(expected)


@pytest.mark.parametrize("verdict", ["sure", {"approved": "false"}, {"approved": False, "feedback": "unsupported"}])
def test_failed_verification_never_reaches_leader(verdict):
    requests = []
    team = Swarm(
        [capture("lead", requests), member("worker", "uncertain"), member("checker", verdict)],
        strategy=Cooperative(require_verification=True),
    )
    with pytest.raises(VerificationError):
        team.sync.invoke("Investigate")
    assert not requests


def test_reviewer_revises_draft_and_observes_round_limit():
    requests = []
    review = {"approved": False, "feedback": "Missing date"}
    team = Swarm(
        [
            capture("lead", requests),
            member("editor", "open", "open Monday"),
            member("checker", review, {"approved": True}),
        ],
        strategy="reviewer",
    )
    task = team.sync.run_task(Task.create_infer("When?"))
    assert [item["agent"] for item in task.metadata["subagent_runs"]] == ["editor", "checker", "editor", "checker"]
    assert data(requests[0])["draft"] == "open Monday"
    decisions = [e["payload"]["approved"] for e in task.metadata["run_events"] if e["type"] == "swarm.review"]
    assert decisions == [False, True]
    rejected = Swarm(
        [capture("lead", requests), member("writer", "opening"), member("reviewer", review)],
        strategy=Reviewer(max_rounds=1),
    )
    with pytest.raises(VerificationError, match="Missing date"):
        rejected.sync.invoke("When?")
    assert len(requests) == 1


def test_competition_prefers_measured_winner_and_rejects_bad_scores():
    requests = []
    members = [capture("lead", requests), member("a", "10"), member("b", "8")]
    team = Swarm(members, strategy=Competitive(score=lambda _name, answer: float(answer)))
    assert team.sync.invoke("Benchmark") == "ok"
    assert data(requests[-1]) == {"scores": {"a": 10, "b": 8}, "winner": "a", "answer": "10"}
    assert Swarm(members, strategy="competitive").sync.invoke("Pick") == "ok"
    assert data(requests[-1]) == {"a": "10", "b": "8"}
    with pytest.raises(ValueError, match="finite"):
        Swarm(members, strategy=Competitive(score=lambda *_: float("nan"))).sync.invoke("Pick")


@pytest.mark.asyncio
async def test_scheduled_calls_inherit_policies_and_budget_and_cancel_all_workers():
    requests = []
    denied = member("lead", "unused", policy=CapabilityPolicy({"agent.delegate": "deny"}))
    worker = capture("worker", requests)
    with pytest.raises(ActionDeniedError):
        await Swarm([denied, worker], strategy="parallel").invoke("run")
    assert not requests
    with pytest.raises(BudgetExceededError):
        await Swarm([member("lead"), worker], strategy="parallel").invoke("run", budget=RunBudget(max_llm_calls=1))
    assert requests == ["run"]

    started, stopped = asyncio.Event(), asyncio.Event()

    class Waiting(Agent):
        async def handle_task(self, task):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    team = Swarm([member("lead"), Waiting(name="wait", llm="mock", verbosity=0)], strategy="parallel")
    async with asyncio.timeout(3):
        handle = team.start_run("run")
        await started.wait()
        await handle.cancel()
        assert (await handle.result()).status == "canceled"
        assert stopped.is_set()


def test_typed_repair_does_not_repeat_the_scheduled_work():
    requests = []
    team = Swarm(
        [member("lead", "bad JSON", {"count": 3}), capture("worker", requests)],
        strategy="parallel",
        budget=SwarmBudget(max_concurrency=1),
    )
    with team.bind() as tracker:
        assert team.sync.invoke_typed("Count", dict[str, int], max_attempts=2) == {"count": 3}
    assert len(requests) == 1
    assert tracker.usage.llm_calls == 3
