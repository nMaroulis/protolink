"""Aggregate controls cover native inference, supervised work and independent roots."""

import asyncio
from dataclasses import replace
from typing import ClassVar

import pytest

from protolink import (
    Agent,
    AgentGroup,
    BudgetExceededError,
    CheckpointMismatchError,
    RoutedLLM,
    RunBudget,
    RunContext,
    RunInterrupted,
    Swarm,
    SwarmBudget,
    current_swarm_budget,
)
from protolink.discovery import Registry
from protolink.llms import MockLLM
from protolink.llms.parsing import ActionParseError
from protolink.tools import ask_user_tool


class Reported(MockLLM):
    """Fixed counts differ from the prompt estimate so double charging is visible."""

    usage: ClassVar = {"input_tokens": 25, "output_tokens": 10_000}

    def call_action(self, history, **kwargs):
        return replace(super().call_action(history, **kwargs), metadata={"usage": self.usage})

    async def call_action_stream(self, history, **kwargs):
        return replace(await super().call_action_stream(history, **kwargs), metadata={"usage": self.usage})


def member(name, llm=None, **options):
    return Agent(name=name, llm=llm or Reported(), verbosity=0, **options)


def ask(name):
    return {"type": "agent_call", "agent": name, "action": "infer", "prompt": "verify"}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_concurrency", 0),
        ("max_concurrency", True),
        ("max_total_tokens", 2.5),
        ("max_total_tokens", -1),
        ("currency", ""),
        ("max_cost", float("nan")),
        ("max_runtime_seconds", float("inf")),
    ],
)
def test_invalid_limits(key, value):
    with pytest.raises(ValueError, match=key):
        SwarmBudget(**{key: value})


@pytest.mark.asyncio
async def test_nested_calls_release_slots_and_reconcile_even_without_metrics_events():
    model = Reported(sequential_responses=[ask("child"), "verified"])
    child_model = Reported()
    for llm in (model, child_model):
        llm.configure_metrics(input_cost_per_million=2, output_cost_per_million=3, enabled=False)
    budget = SwarmBudget(max_concurrency=1, max_total_tokens=30_075, max_cost=0.09015)
    team = Swarm([member("lead", model), member("child", child_model)], budget=budget)
    with team.bind() as tracker:
        async with asyncio.timeout(3):
            assert await team.invoke("Check") == "verified"
        snapshot = tracker.usage
        assert snapshot.llm_calls == 3
        assert (snapshot.input_tokens, snapshot.output_tokens, snapshot.total_tokens) == (75, 30_000, 30_075)
        assert snapshot.cost == pytest.approx(0.09015)
        assert snapshot.estimated_calls == snapshot.unpriced_calls == 0
        with pytest.raises(BudgetExceededError, match="max_total_tokens"):
            await team.invoke("more")
        assert tracker.usage.llm_calls == 3
    assert current_swarm_budget() is None


@pytest.mark.asyncio
async def test_broadcast_shares_one_tracker_while_separate_submissions_start_fresh():
    team = Swarm(
        [member("first"), member("second")],
        budget=SwarmBudget(max_total_tokens=10_025, max_concurrency=1),
    )
    results = await team.broadcast("report")
    assert results["first"].status == "completed"
    assert results["second"].status == "failed"
    assert results["second"].task.metadata["blockers"][0]["decision"]["limit_name"] == "max_total_tokens"
    with team.bind() as tracker:
        handle = team.start_run("report", agent="second")
    assert (await handle.result()).status == "completed"
    assert tracker.usage.llm_calls == 1
    assert current_swarm_budget() is None


@pytest.mark.asyncio
async def test_unpriced_or_wrong_currency_model_stops_before_dispatch():
    for model in (
        Reported(),
        Reported().configure_metrics(input_cost_per_million=1),
        Reported().configure_metrics(input_cost_per_million=1, output_cost_per_million=1, currency="EUR"),
    ):
        with SwarmBudget(max_cost=5).track() as tracker:
            with pytest.raises(BudgetExceededError, match="max_cost requires") as error:
                await member("lead", model).invoke("check")
            assert error.value.decision.metadata["scope"] == "swarm"
            assert tracker.usage.llm_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["max_total_tokens", "max_cost"])
async def test_post_response_overshoot_retains_usage_and_cannot_trigger_a_tool(limit):
    effects = []

    def send():
        effects.append(True)

    model = Reported(sequential_responses=[{"type": "tool_call", "tool": "send", "args": {}}])
    model.configure_metrics(input_cost_per_million=1, output_cost_per_million=1)
    budget = SwarmBudget(**{limit: 5_000 if limit == "max_total_tokens" else 0.005})
    with budget.track() as tracker:
        result = await member("lead", model, tools=[send]).start_run("send").result()
    assert not effects
    assert result.status == "failed"
    (blocker,) = result.task.metadata["blockers"]
    assert blocker["decision"]["limit_name"] == limit
    assert tracker.usage.llm_calls == 1
    assert tracker.usage.cost == pytest.approx(0.010025)
    assert tracker.usage.total_tokens == 10_025


@pytest.mark.asyncio
async def test_per_run_rejection_does_not_consume_aggregate_call_or_leak_slots():
    agent = member("lead")
    with SwarmBudget(max_concurrency=1).track() as tracker:
        with pytest.raises(BudgetExceededError, match="max_llm_calls"):
            await agent.invoke("test", budget=RunBudget(max_llm_calls=0))
        assert tracker.usage.llm_calls == 0
        async with asyncio.timeout(2):
            await agent.invoke("test")
        assert tracker.usage.llm_calls == 1


@pytest.mark.asyncio
async def test_failed_attempt_uses_its_own_price_and_fallback_checks_fresh_profile():
    class Unavailable(MockLLM):
        def call(self, history):
            raise ConnectionError("temporary")

    fixed = Unavailable().configure_metrics(input_cost_per_million=2, output_cost_per_million=1)
    fallback = MockLLM(default_response="OK").configure_metrics(input_cost_per_million=2, output_cost_per_million=3)
    model = RoutedLLM({"primary": fixed, "fallback": fallback}, fallbacks=["fallback"])
    with SwarmBudget(max_cost=1).track() as tracker:
        assert await member("lead", model).invoke("try") == "OK"
        usage = tracker.usage
        assert usage.llm_calls == usage.estimated_calls == 2
        assert usage.cost == pytest.approx((2 * usage.input_tokens + 3 * usage.output_tokens) / 1_000_000)
    model.models["fallback"] = MockLLM()
    with SwarmBudget(max_cost=1).track() as tracker:
        with pytest.raises(BudgetExceededError, match="max_cost requires"):
            await member("lead", model).invoke("try")
        assert tracker.usage.llm_calls == 1


@pytest.mark.asyncio
async def test_malformed_provider_response_cannot_bypass_output_charge():
    class Malformed(Reported):
        def call_action(self, *args, **kwargs):
            error = ActionParseError("invalid action", feedback="retry", raw_response="invalid")
            error.metadata["usage"] = self.usage
            raise error

    with SwarmBudget(max_total_tokens=5_000).track() as tracker:
        with pytest.raises(BudgetExceededError, match="max_total_tokens"):
            await member("lead", Malformed()).invoke("test")
        assert tracker.usage.llm_calls == 1
        assert tracker.usage.output_tokens == 10_000


@pytest.mark.asyncio
async def test_concurrent_calls_reserve_input_and_bound_provider_slots():
    entered, finish = asyncio.Event(), asyncio.Event()

    class Held(MockLLM):
        async def call_action(self, history, **kwargs):
            entered.set()
            await finish.wait()
            return super().call_action(history, **kwargs)

    async with asyncio.timeout(3):
        with SwarmBudget(max_concurrency=1).track() as tracker:
            first = asyncio.create_task(member("first", Held()).invoke("a"))
            await entered.wait()
            second = asyncio.create_task(member("second", Held()).invoke("b"))
            await asyncio.sleep(0)
            assert tracker.usage.llm_calls == 1
            assert tracker.usage.total_tokens == tracker.usage.input_tokens > 0
            finish.set()
            await asyncio.gather(first, second)
            assert tracker.usage.llm_calls == tracker.usage.estimated_calls == 2
            assert tracker.usage.unpriced_calls == 2
            assert tracker.usage.cost is None


@pytest.mark.asyncio
async def test_an_outstanding_input_reservation_blocks_another_call():
    entered, finish = asyncio.Event(), asyncio.Event()

    class Held(MockLLM):
        async def call_action(self, history, **kwargs):
            entered.set()
            await finish.wait()
            return super().call_action(history, **kwargs)

    agent = member("lead", Held())
    with SwarmBudget(max_total_tokens=0).track():
        with pytest.raises(BudgetExceededError) as denied:
            await agent.invoke("test")
    budget = SwarmBudget(max_total_tokens=denied.value.decision.observed)
    with budget.track() as tracker:
        async with asyncio.timeout(3):
            first = asyncio.create_task(agent.invoke("test"))
            await entered.wait()
            try:
                with pytest.raises(BudgetExceededError, match="max_total_tokens"):
                    await member("second").invoke("test")
                assert tracker.usage.llm_calls == 1
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
    assert tracker.usage.input_tokens == budget.max_total_tokens


@pytest.mark.asyncio
async def test_runtime_interrupts_in_flight_provider_and_preserves_a_native_failure():
    stopped = asyncio.Event()

    class Held(MockLLM):
        async def call_action_stream(self, history, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

    async with asyncio.timeout(3):
        agent = member("lead", Held())
        with SwarmBudget(max_runtime_seconds=0.2).track():
            result = await agent.start_run("hang").result()
    assert result.status == "failed"
    assert stopped.is_set()
    assert result.task.metadata["blockers"][0]["decision"]["limit_name"] == "max_runtime_seconds"


@pytest.mark.asyncio
async def test_deadline_keeps_custom_streaming_handler_and_user_cancellation():
    entered = asyncio.Event()

    class Held(Agent):
        async def handle_task_streaming(self, task):
            entered.set()
            await asyncio.Event().wait()
            yield task

    team = Swarm([Held(name="lead", verbosity=0)], budget=SwarmBudget(max_runtime_seconds=10))
    async with asyncio.timeout(3):
        handle = team.start_run("hang")
        await entered.wait()
        await handle.cancel("stop")
        assert (await handle.result()).status == "canceled"


@pytest.mark.asyncio
async def test_transport_detaches_local_tracker_even_for_in_process_registry():
    observed = []

    def observe(request):
        observed.append(current_swarm_budget())

    registry = Registry(url="runtime://budget-directory", transport="runtime", verbosity=0)
    remote = member("remote", transport="runtime", hooks=[observe])
    lead = member("lead", Reported(sequential_responses=[ask("remote"), "done"]), transport="runtime")
    async with AgentGroup([remote], registry=registry, own_registry=True):
        swarm = Swarm([lead], registry=registry, remote=["remote"])
        with SwarmBudget(max_total_tokens=21_000).track() as tracker:
            assert await swarm.invoke("review") == "done"
            assert tracker.usage.total_tokens == 20_050
    assert observed == [None]


@pytest.mark.asyncio
async def test_durable_resume_preserves_limits_and_checkpointed_usage(tmp_path):
    model = Reported(
        sequential_responses=[{"type": "tool_call", "tool": "ask_user", "args": {"question": "ok?"}}, "done"]
    )
    lead = member("lead", model, tools=[ask_user_tool()], durability=tmp_path / "runs.db")
    budget = SwarmBudget(max_total_tokens=15_000)
    with budget.track() as original:
        with pytest.raises(RunInterrupted) as pause:
            await lead.invoke("ask")
        assert original.usage.total_tokens == 10_025
    with pytest.raises(CheckpointMismatchError):
        await lead.resume_task(pause.value.run_id)
    with budget.track() as resumed:
        with pytest.raises(BudgetExceededError, match="max_total_tokens"):
            await lead.resume_task(pause.value.run_id, request_id=pause.value.interruption.request_id, answer="yes")
        assert resumed.usage.total_tokens == 20_050


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_resuming_two_broadcast_members_counts_shared_usage_once(tmp_path, reverse):
    question = {"type": "tool_call", "tool": "ask_user", "args": {"question": "ok?"}}
    team = Swarm(
        [
            member(
                name,
                Reported(sequential_responses=[question, "done"]).configure_metrics(
                    input_cost_per_million=2, output_cost_per_million=3
                ),
                tools=[ask_user_tool()],
                durability=tmp_path / "runs.db",
            )
            for name in ("lead", "worker")
        ],
        budget=SwarmBudget(max_total_tokens=45_000, max_cost=0.1202),
    )
    results = await team.broadcast("ask", max_concurrency=1)
    with team.bind() as tracker:
        for name in sorted(results, reverse=reverse):
            task = results[name].task
            output = await team.agents[name].resume(
                RunContext.from_task(task).run_id, request_id=task.metadata["interruption"]["request_id"], answer="yes"
            )
            assert output == "done"
        assert tracker.usage.llm_calls == 4
        assert tracker.usage.total_tokens == 40_100
        assert tracker.usage.cost == pytest.approx(0.1202)


@pytest.mark.asyncio
async def test_deadline_covers_direct_inference_without_agent():
    class Waiting(MockLLM):
        async def call_action(self, history, **kwargs):
            await asyncio.Event().wait()

    async with asyncio.timeout(2):
        with SwarmBudget(max_runtime_seconds=0.1).track():
            with pytest.raises(BudgetExceededError, match="max_runtime_seconds"):
                await Waiting().infer(query="wait", tools={})


@pytest.mark.asyncio
async def test_invalid_provider_total_cannot_erase_observed_usage():
    class Inconsistent(Reported):
        usage: ClassVar = {**Reported.usage, "total_tokens": 0}

    with SwarmBudget(max_total_tokens=5_000).track() as tracker:
        with pytest.raises(BudgetExceededError, match="max_total_tokens"):
            await member("lead", Inconsistent()).invoke("test")
        assert tracker.usage.total_tokens == 10_025


@pytest.mark.asyncio
async def test_malformed_action_with_transport_keywords_is_charged_before_correction():
    class Malformed(Reported):
        def call_action(self, *args, **kwargs):
            error = ActionParseError("connection error", feedback="retry", raw_response="invalid")
            error.metadata["usage"] = self.usage
            raise error

    with SwarmBudget(max_total_tokens=5_000).track() as tracker:
        with pytest.raises(BudgetExceededError, match="max_total_tokens"):
            await member("lead", Malformed()).invoke("test")
        assert tracker.usage.llm_calls == 1
        assert tracker.usage.output_tokens == 10_000
