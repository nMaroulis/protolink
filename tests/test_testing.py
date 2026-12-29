"""Simulations exercise real agent decisions with no live tool or peer fallback."""

import asyncio
import json

import pytest

from protolink import (
    Agent,
    AgentHooks,
    ApprovalDecision,
    CapabilityPolicy,
    EchoAgent,
    EvaluationCase,
    Knowledge,
    Message,
    Part,
    RunBudget,
    RunContext,
    RunReport,
    Task,
    ToolRejectedError,
    evaluate,
    tool_used,
)
from protolink.llms import MockLLM
from protolink.testing import Simulation, UnexpectedCallError, agent_call, record_tools, tool_call
from protolink.tools.prepared import PreparedTool


def stock(sku: str, quantity: int) -> int:
    raise AssertionError("live inventory")


def lookup(quantity=2):
    return {"type": "tool_call", "tool": "stock", "args": {"sku": "mug", "quantity": quantity}}


def infer(name="reviewer", prompt="Check the draft"):
    return {"type": "agent_call", "action": "infer", "agent": name, "prompt": prompt}


def scripted(*steps, **options):
    return Agent(
        name="shop",
        llm=MockLLM(sequential_responses=list(steps)),
        tools=options.pop("tools", [stock]),
        verbosity=0,
        **options,
    )


def test_sync_direct_task_requires_no_model_and_keeps_source_intact():
    calls = []

    def store(name: str):
        calls.append(name)
        return "real"

    source = Agent(name="shop", tools=[store], verbosity=0)
    task = Task.create_tool_call("store", {"name": "order"})
    before = task.to_dict()
    simulation = Simulation(source).mock_tool("store", returns=None)
    result = simulation.sync.run(task)
    result.assert_completed()
    result.assert_tool_called_once("store", name="order")
    result.assert_tool_not_called("stock")
    assert result.output is None
    assert result.report.metadata["simulation"]["agent"] == "shop"
    assert result.task.metadata["simulation"] is True
    assert task.to_dict() == before and not calls
    assert source.sync.call_tool("store", name="live") == "real"
    assert calls == ["live"]


@pytest.mark.asyncio
async def test_real_model_observation_validation_and_call_order():
    def reply(history, _prompt):
        if history.messages[-1]["role"] == "user":
            return lookup("2")
        return f"available={json.loads(history.messages[-1]['content'])['result']}"

    source = Agent(name="shop", tools=[stock], llm=MockLLM(response_callback=reply), verbosity=0)
    sim = Simulation(source)
    sim.mock_tool("stock", args=lookup()["args"], returns=0)
    sim.mock_tool("stock", returns=999)
    result = await sim.run("Check inventory")
    result.assert_completed()
    result.assert_tool_called("stock", sku="mug")
    result.assert_tool_called_once("stock", quantity=2)
    result.assert_call_order("stock")
    assert result.output == "available=0"
    assert result.tool_evidence[0].result_omitted
    with pytest.raises(AssertionError, match="arguments"):
        result.assert_tool_called("stock", quantity=3)
    with pytest.raises(AssertionError, match="observed 1"):
        result.assert_tool_not_called("stock")
    with pytest.raises(AssertionError, match="order"):
        result.assert_call_order("stock", "stock")
    with pytest.raises(RuntimeError, match=r"await simulation\.run"):
        sim.sync.run("test")


@pytest.mark.asyncio
async def test_unmatched_and_unknown_requests_cannot_pass_even_after_a_correction():
    live = []

    def send_email(body: str):
        live.append(body)

    action = {"type": "tool_call", "tool": "send_email", "args": {"body": "confidential"}}
    source = scripted(action, "Drafted", tools=[send_email])
    sim = Simulation(source).mock_tool("send_email", returns=True, args={"body": "other"})
    for scenario in (Simulation(source), sim):
        with pytest.raises(UnexpectedCallError, match="send_email") as error:
            await scenario.run("only draft")
        assert "confidential" not in str(error.value)
    for action in (lookup(), infer()):
        with pytest.raises(UnexpectedCallError):
            await Simulation(scripted(action, "nothing happened", tools=[])).run("test")
    with pytest.raises(UnexpectedCallError):
        await sim.run(Task.create_tool_call("missing"))
    assert not live


@pytest.mark.asyncio
async def test_no_live_preparation_executor_registry_or_model_factory_and_policy_is_enforced():
    live = []

    def forbidden(*args, **kwargs):
        live.append("called")
        raise AssertionError("production dependency")

    tool = PreparedTool(stock, prepare=forbidden, execute=forbidden, capabilities=("inventory.read",))
    approvals = []

    async def approve(request, context):
        approvals.append(request.action.name)
        return ApprovalDecision(approved=True, request_id=request.request_id)

    source = Agent(
        name="shop",
        tools=[tool],
        policy=CapabilityPolicy({"inventory.read": "require_approval"}),
        approval_handler=approve,
        llm_factory=forbidden,
        verbosity=0,
    )
    source.discover_agents = forbidden
    sim = Simulation(source, llm=MockLLM(sequential_responses=[lookup(), "done"]))
    sim.mock_tool("stock", returns=3)
    approved = await sim.run("check")
    approved.assert_completed()
    assert approvals == ["stock"] and approved.report.approvals
    for options in (
        {"budget": RunBudget(max_tool_calls=0)},
        {"context": RunContext(permissions={"inventory.read": False})},
    ):
        blocked = await sim.run("check", **options)
        blocked.assert_tool_not_called("stock")
        assert blocked.status == "failed"
        with pytest.raises(AssertionError, match="failed"):
            blocked.assert_completed()
    assert not live


@pytest.mark.asyncio
async def test_validation_errors_and_explicit_rejections_keep_normal_correction_semantics():
    sim = Simulation(scripted(lookup("bad"), lookup(5), lookup(1), "Reserved one"))
    sim.mock_tool("stock", args=lookup(5)["args"], raises=ToolRejectedError("Choose fewer", code="too_many"))
    sim.mock_tool("stock", args=lookup(1)["args"], returns=True)
    result = await sim.run("reserve")
    result.assert_completed()
    assert [entry.outcome for entry in result.tool_evidence] == ["rejected", "rejected", "completed"]
    assert [call.arguments["quantity"] for call in result.calls] == [5, 1]
    with pytest.raises(AssertionError, match="observed 2"):
        result.assert_tool_called_once("stock", quantity=1)


@pytest.mark.asyncio
async def test_fixture_exceptions_are_execution_failures():
    for sim in (
        Simulation(scripted(lookup())).mock_tool("stock", raises=TimeoutError("warehouse offline")),
        Simulation(scripted(infer())).mock_agent("reviewer", raises=TimeoutError("reviewer offline")),
    ):
        result = await sim.run("test")
        assert result.status == "failed" and "offline" in str(result.error)
        assert len(result.calls) == 1


@pytest.mark.asyncio
async def test_synthetic_and_configured_peers_and_worker_aliases_use_real_supervision():
    live = []
    child = Agent(name="warehouse", llm=MockLLM(response_callback=lambda *_: live.append("live")), tools=[stock])
    delegated = {**lookup(), "type": "agent_call", "action": "tool_call", "agent": "warehouse"}
    facade = {**lookup(3), "tool": "check_stock"}
    source = scripted(infer(), infer("warehouse"), delegated, facade, "ok", subagents=[child])
    source.add_worker_tool("warehouse", name="check_stock", tool="stock")
    sim = Simulation(source)
    sim.mock_agent("reviewer", prompt="Check the draft", returns="approved")
    sim.mock_agent("warehouse", returns={"status": "ready"})
    sim.mock_tool("stock", agent="warehouse", returns=4)
    result = await sim.run("check")
    result.assert_completed()
    result.assert_agent_called("reviewer", prompt="Check the draft")
    result.assert_agent_called("warehouse", tool="stock")
    result.assert_call_order("reviewer", "warehouse", "warehouse.stock", "warehouse.stock")
    result.assert_tool_called("stock", quantity=3)
    assert all(item.parent_action_id and item.agent_name == "warehouse" for item in result.tool_evidence)
    assert len(result.tool_evidence) == 2 and not live
    assert "reviewer" not in source.subagents
    with pytest.raises(AssertionError):
        result.assert_agent_called("warehouse", prompt="different")
    with pytest.raises(UnexpectedCallError, match="warehouse"):
        await Simulation(scripted(infer("warehouse"), subagents=[child])).run("test")
    with pytest.raises(UnexpectedCallError, match=r"warehouse\.stock"):
        await Simulation(scripted(delegated, subagents=[child])).mock_tool("stock", returns=1).run("test")
    assert not live


@pytest.mark.asyncio
async def test_worker_alias_cannot_silently_follow_a_replacement():
    worker = Agent(name="warehouse", tools=[stock])
    source = scripted("done", subagents=[worker])
    source.add_worker_tool("warehouse", name="check_stock", tool="stock")
    sim = Simulation(source, script=[tool_call("check_stock", **lookup()["args"]), "done"])
    sim.mock_tool("stock", agent="warehouse", returns=1)
    source.subagents["warehouse"] = Agent(name="warehouse", tools=[stock])
    with pytest.raises(ValueError, match="originally registered"):
        await sim.run("check")


@pytest.mark.asyncio
async def test_evaluation_scores_actual_child_receipts_and_ignores_delegation_envelopes():
    source = Agent(name="shop", subagents=[Agent(name="warehouse", tools=[stock])])
    sim = Simulation(
        source,
        script=[agent_call("reviewer", "check"), agent_call("warehouse", tool_call("stock", **lookup()["args"])), "ok"],
    )
    sim.mock_agent("reviewer", returns="yes")
    sim.mock_tool("stock", agent="warehouse", returns=1)
    report = await evaluate(sim, [EvaluationCase("check", "check")], checks=[tool_used("stock"), tool_used("reviewer")])
    assert report.samples[0].error is None
    assert report.to_dict()["scores"] == {"execution_completed": 1, "tool_used:stock": 1, "tool_used:reviewer": 0}
    assert report.to_dict()["total_usage"]["tool_calls"] == 1


@pytest.mark.asyncio
async def test_evaluation_preserves_unexpected_call_when_a_check_also_fails():
    def broken_check(sample):
        raise ValueError("no score")

    report = await evaluate(Simulation(scripted(lookup())), [EvaluationCase("stock", "check")], checks=[broken_check])
    assert "UnexpectedCallError" in report.samples[0].error
    assert "no score" in report.samples[0].error


@pytest.mark.asyncio
async def test_record_real_tools_then_replay_exactly_including_repeated_calls_and_falsey_results():
    effects = []

    def receipt(index: int):
        effects.append(index)
        return [None, False, {"value": 0}][len(effects) - 1]

    def request(steps):
        parts = [Part.tool_call(tool_name="receipt", args={"index": i}) for i in steps]
        return Task.create(Message(role="user", parts=parts))

    steps = [1, 1, 2]
    source = Agent(name="shop", tools=[receipt], verbosity=0)
    live = await source.start_run(request(steps)).result()
    assert effects == [1, 1, 2]
    fixtures = json.loads(json.dumps(record_tools(RunReport.from_dict(live.report.to_dict()))))
    assert [row["result"] for row in fixtures] == [None, False, {"value": 0}]
    sim = Simulation(source, fixtures=fixtures)
    for script in (steps, steps[:1], list(reversed(steps)), [*steps, 3]):
        if script == steps:
            result = await sim.run(request(script))
            result.assert_completed()
            assert record_tools(result.report) == fixtures
        else:
            with pytest.raises(UnexpectedCallError):
                await sim.run(request(script))
    assert effects == [1, 1, 2]


@pytest.mark.asyncio
async def test_recording_refuses_hidden_results_and_failed_receipts():
    for sim in (
        Simulation(scripted(lookup(), "ok")).mock_tool("stock", returns="hidden"),
        Simulation(scripted(lookup())).mock_tool("stock", raises=ValueError("error")),
    ):
        result = await sim.run("check")
        with pytest.raises(ValueError, match="visible"):
            record_tools(result.report)


@pytest.mark.asyncio
async def test_repeat_runs_concurrency_and_evaluation_keep_fixtures_isolated():
    def edit(observation):
        observation.result.append("edited")

    data = ["original"]
    source = scripted(lookup(), "done", expose_tool_results=True, hooks=[AgentHooks(after_tool=edit)])
    sim = Simulation(source).mock_tool("stock", returns=data)
    first, second = await asyncio.gather(sim.run("one"), sim.run("two"))
    first.assert_completed()
    second.assert_completed()
    first.tool_evidence[0].result.append("user")
    assert data == second.tool_evidence[0].result == ["original"]
    assert source.llm._current_seq_idx == 0
    cases = [EvaluationCase("stock", "check", "done")]
    experiment = await evaluate(sim, cases, repetitions=2, checks=[tool_used("stock")])
    assert experiment.passed
    assert all(sample.report.metadata["simulation"] for sample in experiment.samples)
    assert (await evaluate(lambda: sim, cases, repetitions=2, concurrency=2)).passed
    failure = await evaluate(Simulation(source), cases)
    assert not failure.passed and "UnexpectedCallError" in failure.samples[0].error
    assert failure.samples[0].report.metadata["simulation"]["agent"] == "shop"
    assert failure.to_dict()["samples"][0]["simulation"] is True


@pytest.mark.asyncio
async def test_knowledge_fixtures_keep_private_passages_out_of_reports_and_never_query_the_source():
    queries = []
    manual = Knowledge(name="manual", retriever=lambda query: queries.append(query))
    search = {"type": "tool_call", "tool": "search_manual", "args": {"query": "replacement"}}
    agent = scripted(search, "ok", knowledge=manual, expose_tool_results=True)
    sim = Simulation(agent).mock_tool("search_manual", returns={"hits": [{"text": "private passage"}]})
    result = await sim.run("look it up")
    result.assert_completed()
    result.assert_tool_called_once("search_manual", query="replacement")
    assert result.tool_evidence[0].result_omitted
    assert "private passage" not in json.dumps(result.report.to_dict())
    with pytest.raises(ValueError, match="visible"):
        record_tools(result.report)
    forced = await sim.run(Task.create_infer("look it up", metadata={"retrieval": "always"}))
    assert forced.status == "failed"
    assert not queries


@pytest.mark.asyncio
async def test_delegated_knowledge_is_not_recordable_even_with_public_results():
    child = Agent(name="library", knowledge=Knowledge(lambda query: [], name="manual"))
    source = Agent(name="shop", subagents=[child], expose_tool_results=True)
    sim = Simulation(source, script=[agent_call("library", tool_call("search_manual", query="help")), "ok"])
    sim.mock_tool("search_manual", agent="library", returns={"hits": [{"text": "private passage"}]})
    result = await sim.run("check")
    result.assert_completed(output="ok")
    result.assert_tool_outcomes("search_manual", "completed", agent="library")
    assert "private passage" not in json.dumps(result.report.to_dict())
    with pytest.raises(ValueError, match="visible"):
        record_tools(result.report)


@pytest.mark.asyncio
async def test_recorded_arguments_require_exact_json_types_and_run_cursors_are_independent():
    def enabled(settings: dict) -> bool:
        return settings["value"] is False

    agent = Agent(name="shop", tools=[enabled], verbosity=0)

    def request(value):
        return Task.create_tool_call("enabled", {"settings": {"value": value}})

    recorded = await agent.start_run(request(value=False)).result()
    sim = Simulation(agent, fixtures=record_tools(recorded.report))
    first, second = await asyncio.gather(sim.run(request(value=False)), sim.run(request(value=False)))
    assert first.output is True and second.output is True
    with pytest.raises(UnexpectedCallError) as error:
        await sim.run(request(0))
    assert error.value.result.calls[0].arguments["settings"]["value"] == 0
    with pytest.raises(AssertionError):
        first.assert_tool_called("enabled", settings={"value": 0})


@pytest.mark.asyncio
async def test_recorded_tool_result_drives_a_different_model_without_touching_the_source():
    live = []

    def price(sku: str) -> int:
        live.append(sku)
        return 42

    action = {"type": "tool_call", "tool": "price", "args": {"sku": "book"}}
    agent = scripted(action, "done", tools=[price], expose_tool_results=True)
    recorded = await agent.start_run("price").result()

    def candidate(history, _prompt):
        last = history.messages[-1]
        return action if last["role"] == "user" else f"Price is {json.loads(last['content'])['result']}"

    sim = Simulation(agent, fixtures=record_tools(recorded.report), llm=MockLLM(response_callback=candidate))
    result = await sim.run("price")
    result.assert_completed()
    assert result.output == "Price is 42" and live == ["book"]


@pytest.mark.asyncio
async def test_canceling_a_simulation_drains_the_model():
    started = asyncio.Event()
    stopped = asyncio.Event()

    class Slow(MockLLM):
        async def call_stream(self, history):
            started.set()
            try:
                await asyncio.sleep(30)
                yield "unreachable"
            finally:
                stopped.set()

    simulation = Simulation(Agent(name="slow", llm=Slow(), verbosity=0))
    task = asyncio.create_task(simulation.run("go"))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()


def test_invalid_fixtures_fail_during_setup():
    sim = Simulation(scripted("done"))
    with pytest.raises(ValueError, match="standard Agent"):
        Simulation(EchoAgent(verbosity=0))
    with pytest.raises(ValueError, match="fresh"):
        sim.sync.run(Task.create_infer("old").complete("done"))
    with pytest.raises(ValueError, match="registered"):
        sim.mock_tool("typo", returns=1)
    with pytest.raises(ValueError, match="exactly one"):
        sim.mock_tool("stock")
    with pytest.raises(ValueError, match="exactly one"):
        sim.mock_tool("stock", returns=None, raises=ValueError("failed"))
    with pytest.raises(ValueError, match="Duplicate"):
        sim.mock_tool("stock", returns=1).mock_tool("stock", returns=2)
    with pytest.raises(ValueError, match="recorded"):
        Simulation(scripted("done"), fixtures=[]).mock_tool("stock", returns=1)
    with pytest.raises(ValueError):
        Simulation(scripted("done"), fixtures=[{"agent": "shop", "tool": "stock", "args": {}}])
    with pytest.raises(ValueError, match="peer name"):
        sim.mock_agent("shop", returns="no")


def test_short_script_restarts_each_run_and_keeps_final_text_literal():
    def forbidden():
        raise AssertionError("The configured model should be replaced")

    original = Agent(name="shop", tools=[stock], llm_factory=forbidden, verbosity=0)
    text = json.dumps(lookup(999))
    sim = Simulation(
        original, script=[tool_call("stock", sku="mug", quantity=2), agent_call("reviewer", "Check"), text]
    )
    sim.mock_tool("stock", returns=4)
    sim.mock_agent("reviewer", returns="ok")
    for _ in range(2):
        run = sim.sync.run("check")
        run.assert_completed(output=text)
        run.assert_agent_called("reviewer", prompt="Check")
        run.assert_call_order("stock", "reviewer")
        run.assert_tool_outcomes("stock", "completed")
        with pytest.raises(AssertionError, match="output"):
            run.assert_completed(output="wrong")
        with pytest.raises(AssertionError, match="Expected failure"):
            run.assert_failed()


@pytest.mark.asyncio
async def test_scripted_recovery_distinguishes_validation_from_execution():
    sim = Simulation(
        Agent(name="shop", tools=[stock]),
        script=[
            tool_call("stock", sku="mug"),
            tool_call("stock", sku="mug", quantity=2),
            "Checked.",
        ],
    ).mock_tool("stock", returns=0)
    run = await sim.run("check")
    run.assert_completed(output="Checked.")
    run.assert_tool_called_once("stock", quantity=2)
    run.assert_tool_outcomes("stock", "rejected", "completed")
    with pytest.raises(AssertionError, match="observed"):
        run.assert_tool_outcomes("stock", "completed")
    experiment = await evaluate(sim, [EvaluationCase("stock", "check", "Checked.")], repetitions=2)
    assert experiment.passed


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_approval_fixture_matches_owner_and_decision_and_never_touches_registered_handlers(approved):
    calls = []

    def live(*_args):
        calls.append("live")
        return True

    child = Agent(
        name="warehouse", policy=CapabilityPolicy({"orders.write": "require_approval"}), approval_handler=live
    )

    @child.tool(capabilities=["orders.write"])
    def reserve(count: int):
        calls.append("reservation")

    shop = Agent(
        name="shop",
        subagents=[child],
        policy=CapabilityPolicy({"agent.delegate": "require_approval"}),
        approval_handler=live,
    )
    script = [agent_call("warehouse", tool_call("reserve", count=2)), "Done"]
    sim = Simulation(shop, script=script)
    sim.mock_approval("warehouse", approved=True)
    sim.mock_approval("reserve", agent="warehouse", approved=approved)
    sim.mock_tool("reserve", agent="warehouse", returns=2)
    run = await sim.run("reserve")
    run.assert_approval_requested("warehouse", approved=True, agent="shop")
    run.assert_approval_requested("reserve", approved=approved, agent="warehouse")
    with pytest.raises(AssertionError, match="decision"):
        run.assert_approval_requested("reserve", approved=not approved)
    with pytest.raises(AssertionError, match="No approval"):
        run.assert_approval_requested("reserve", agent="shop")
    if approved:
        run.assert_completed(output="Done")
        run.assert_tool_called_once("reserve", count=2)
        run.assert_tool_outcomes("reserve", "completed", agent="warehouse")
    else:
        run.assert_failed()
        run.assert_tool_not_called("reserve")
        run.assert_tool_outcomes("reserve", "rejected", agent="warehouse")
    assert all(
        event["decision"]["decided_by"] == "simulation"
        for event in run.report.approvals
        if event["type"] == "approval.decided"
    )
    # One configured decision makes the whole tree strict. An unmatched
    # request cannot open the child's real approval UI.
    incomplete = Simulation(shop, script=script).mock_approval("warehouse", approved=True)
    with pytest.raises(UnexpectedCallError, match=r"warehouse\.reserve"):
        await incomplete.run("reserve")
    assert not calls


def test_direct_tool_approval_keeps_the_native_policy_and_falsey_output():
    agent = Agent(name="shop", policy=CapabilityPolicy({"orders.write": "require_approval"}))

    @agent.tool(capabilities=["orders.write"])
    def reserve(name: str):
        raise AssertionError("live reservation")

    sim = Simulation(agent).mock_approval("reserve", approved=True).mock_tool("reserve", returns=False)
    task = Task.create_tool_call("reserve", {"name": "order"})
    run = sim.sync.run(task)
    run.assert_approval_requested("reserve", approved=True)
    run.assert_completed(output=False)
    with pytest.raises(AssertionError, match="output"):
        run.assert_completed(output=0)
    denied = sim.sync.run(task, context=RunContext(permissions={"orders.write": "deny"}))
    denied.assert_failed()
    denied.assert_tool_not_called("reserve")
    assert not denied.report.approvals


def test_invalid_scripts_and_approval_rules_are_rejected_early():
    agent = Agent(name="shop")
    for script in ([], "done", [tool_call("stock")]):
        with pytest.raises(ValueError, match="final answer"):
            Simulation(agent, script=script)
    with pytest.raises(TypeError, match="tool_call"):
        Simulation(agent, script=["early", "done"])
    with pytest.raises(ValueError, match="either"):
        Simulation(agent, script=["done"], llm="mock")
    sim = Simulation(agent)
    with pytest.raises(ValueError, match="boolean"):
        sim.mock_approval("stock", approved="yes")
    with pytest.raises(ValueError, match="owner"):
        sim.mock_approval("stock", approved=True, agent="missing")
    with pytest.raises(ValueError, match="Duplicate"):
        sim.mock_approval("stock", approved=True).mock_approval("stock", approved=False)
