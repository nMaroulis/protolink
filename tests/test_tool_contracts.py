"""Strict output checks preserve effects, caller values and failure classifications."""

import json
import sys
import threading
from dataclasses import dataclass
from types import ModuleType
from typing import Annotated

import pytest
from pydantic import BaseModel, Field

from protolink import (
    Agent,
    CheckpointMismatchError,
    DurableExecutionError,
    Part,
    RunAction,
    RunReport,
    SQLiteRunStore,
    Task,
    Tool,
    ToolOutputError,
)
from protolink.cli import main as cli
from protolink.core.durable import configuration_fingerprint
from protolink.llms import MockLLM
from protolink.testing import Simulation, agent_call, tool_call
from protolink.tools.prepared import PreparedTool


def reading() -> int:
    """Get the latest counter."""
    return "not an integer"


class Quote(BaseModel):
    amount: int = Field(serialization_alias="price")
    note: str = Field(exclude=True)


def quote() -> Quote:
    return Quote(amount=7, note="supplier-private")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema", [None, {"$defs": {"quote": Quote.model_json_schema(mode="serialization")}, "$ref": "#/$defs/quote"}]
)
async def test_checked_output_contract_is_stable_when_reloading_an_agent(tmp_path, schema):
    tool = Tool.from_callable(quote, output_schema=schema, validate_output=True)
    agent = Agent(name="shop", tools=[tool], durability=tmp_path / "runs.db")
    result = await agent.start_run(Task.create_tool_call("quote", {})).result()
    restored = Agent.from_dict(json.loads(json.dumps(agent.to_dict())))
    assert restored.tools["quote"].output_schema == agent.tools["quote"].output_schema
    assert configuration_fingerprint(restored) == configuration_fingerprint(agent)
    assert await restored.resume(result.report.context.run_id) == {"price": 7}
    assert await restored.call_tool("quote") == {"price": 7}


@pytest.mark.asyncio
async def test_nested_output_field_maps_use_serialization_aliases():
    tool = Tool.from_callable(
        lambda: {"offer": {"quote": quote()}},
        name="offers",
        output_schema={"offer": {"quote": Quote}},
        validate_output=True,
    )
    result = await Agent(name="shop", tools=[tool]).start_run(Task.create_tool_call("offers", {})).result()
    assert result.output == {"offer": {"quote": {"price": 7}}}
    assert "supplier-private" not in json.dumps(result.report.to_dict())


@pytest.mark.asyncio
async def test_checked_results_cannot_silently_lose_colliding_json_keys():
    def prices() -> dict:
        return {"offers": [{1: "private-first", "1": "private-second"}]}

    result = (
        await Agent(name="shop", tools=[Tool.from_callable(prices, validate_output=True)])
        .start_run(Task.create_tool_call("prices", {}))
        .result()
    )
    assert result.error["code"] == "invalid_tool_output" and not result.evidence
    assert "private-" not in json.dumps(result.report.to_dict())
    valid = {1: "one", 2: "two"}
    assert await Tool.from_callable(lambda: valid, output_schema=dict[int, str], validate_output=True)() is valid


@pytest.mark.asyncio
async def test_validation_is_opt_in_and_serializable():
    assert await Tool.from_callable(reading)() == "not an integer"
    agent = Agent(name="station")
    assert agent.tool(validate_output=True)(reading) is reading
    assert reading() == "not an integer"
    for target in (agent, Agent.from_dict(agent.to_dict())):
        with pytest.raises(ToolOutputError) as error:
            await target.call_tool("reading")
        assert error.value.tool_name == "reading"
        assert error.value.to_dict()["code"] == "invalid_tool_output"
        assert "not an integer" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["42", None, True, float("nan"), float("inf"), -1, 101])
async def test_numeric_outputs_are_strict_and_bounded(value):
    def measure() -> Annotated[float, Field(ge=0, le=100)]:
        return value

    with pytest.raises(ToolOutputError):
        await Tool.from_callable(measure, validate_output=True)()


@pytest.mark.asyncio
async def test_nested_schema_validation_keeps_original_objects_and_defaults():
    class Reading(BaseModel):
        ids: list[int]

    @dataclass
    class Record:
        number: int

    def returns(value):
        return lambda: value

    for result in (Reading(ids=[1, 2]), Record(number=1)):
        tool = Tool.from_callable(returns(result), output_schema=type(result), validate_output=True)
        assert await tool() is result
    schema = {
        "type": "object",
        "properties": {
            "amounts": {"type": "array", "items": {"type": "integer"}},
            "unit": {"type": "string", "default": "USD"},
        },
        "required": ["amounts"],
    }
    for result in ({}, {"amounts": [True]}, {"amounts": [], "private": "sensitive"}):
        with pytest.raises(ToolOutputError) as error:
            await Tool.from_callable(returns(result), output_schema=schema, validate_output=True)()
        assert "sensitive" not in str(error.value)
    value = {"amounts": [1]}
    checked = await Tool.from_callable(lambda: value, output_schema=schema, validate_output=True)()
    assert checked is value and "unit" not in value


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["task", "durable", "inference", "delegated", "simulation"])
async def test_checked_model_uses_the_same_json_in_evidence_artifacts_and_saved_reports(tmp_path, mode):
    class Price(BaseModel):
        amount: float = Field(serialization_alias="unit_price")
        supplier_note: str = Field(exclude=True)

    value = Price(amount=12.50, supplier_note="internal-only")
    expected = {"unit_price": 12.50}
    step = tool_call("lookup")
    if mode == "delegated":
        step = agent_call("shop", step)
    answer = "A mug costs $12.50 [cite:shop.lookup]."
    model = MockLLM(sequential_responses=[step.model_dump(exclude_none=True), answer])
    shop = Agent(
        name="shop",
        llm=model if mode == "inference" else None,
        durability=tmp_path / "checkpoints.db" if mode == "durable" else None,
        expose_tool_results=True,
    )

    @shop.tool(validate_output=True)
    def lookup() -> Price:
        return value

    assert shop.tools["lookup"].output_schema["required"] == ["unit_price"]
    if mode == "task":
        assert await shop.call_tool("lookup") is value
    store = SQLiteRunStore(tmp_path / "reports.db")
    if mode == "simulation":
        result = await Simulation(shop, script=[step, answer]).mock_tool("lookup", returns=value).run("price")
        store.save_report(result.report)
    else:
        target = Agent(name="lead", llm=model, subagents=[shop]) if mode == "delegated" else shop
        request = Task.create_tool_call("lookup", {}) if mode in {"task", "durable"} else "price"
        result = await target.start_run(request, store=store).result()
    assert result.status == "completed" and result.error is None
    if mode in {"task", "durable"}:
        assert result.output == expected
    else:
        assert result.citations[0].agent_name == "shop" and not result.unresolved_citations
    saved = store.get_report(result.report.context.run_id)
    assert saved.citations == result.citations
    assert saved.tool_evidence[0].result == expected
    assert "internal-only" not in json.dumps(saved.to_dict(), allow_nan=False)


@pytest.mark.asyncio
async def test_failure_after_execution_never_retries_or_discloses_return_value():
    calls = []
    action = tool_call("charge", quantity="2").model_dump(exclude_none=True)
    agent = Agent(name="sales", llm=MockLLM(sequential_responses=[action, action, "success"]), expose_tool_results=True)

    @agent.tool(validate_output=True)
    async def charge(quantity: int) -> int:
        calls.append(quantity)
        return "customer-private-value"

    for task in ("buy", Task.create_tool_call("charge", {"quantity": "2"})):
        result = await agent.start_run(task).result()
        assert result.status == "failed"
        assert result.error["code"] == "invalid_tool_output" and result.error["tool"] == "charge"
        (receipt,) = result.tool_evidence
        assert receipt.outcome == "failed" and receipt.error["code"] == "invalid_tool_output"
        assert "customer-private-value" not in json.dumps(result.report.to_dict())
        assert not result.evidence
    assert calls == [2, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("durable", [False, True])
async def test_bad_result_stops_multipart_dispatch_and_reconciliation_checks_final_data(tmp_path, durable):
    calls = []
    path = tmp_path / "state.db" if durable else None

    def charge() -> int:
        calls.append("charge")
        return "unknown"

    def notify() -> str:
        calls.append("notify")
        return "sent"

    def prepare(args, context):
        return RunAction(kind="payment.charge", name="Checkout", payload={"arguments": args})

    def make(**options):
        return Agent(
            name="shop", tools=[Tool.from_callable(charge, action_builder=prepare, **options), notify], durability=path
        )

    agent = make(validate_output=True)
    task = Task.create_tool_call("charge", {})
    task.messages[-1].parts.append(Part.tool_call(tool_name="notify", args={}))
    result = await agent.start_run(task).result()
    assert calls == ["charge"] and result.status == "failed"
    assert result.tool_evidence[0].tool_name == "charge"
    assert result.task.get_last_part().as_tool_output().error == result.tool_evidence[0].error
    if durable:
        run_id = result.report.context.run_id
        action_id = result.tool_evidence[0].action_id
        for changed in (
            make(),
            make(validate_output=True, output_schema={"type": "number"}),
            make(validate_output=True, repair_output=int),
        ):
            with pytest.raises(CheckpointMismatchError):
                await changed.resume(run_id)
        with pytest.raises(ToolOutputError):
            agent.reconcile(run_id, action_id, result="42")
        assert agent.durability.get(run_id).status == "uncertain"
        agent.reconcile(run_id, action_id, result=42)
        resumed = await agent.resume_task(run_id)
        assert resumed.get_output() == "sent"
        report = RunReport.from_task(resumed)
        charge_receipt, notify_receipt = report.tool_evidence
        assert charge_receipt.action_id == action_id and charge_receipt.reconciled
        assert charge_receipt.outcome == "completed" and charge_receipt.result == 42
        assert report.evidence[0].reconciled and not notify_receipt.reconciled
        assert calls == ["charge", "notify"]


@pytest.mark.asyncio
@pytest.mark.parametrize("exposed", [False, True])
@pytest.mark.parametrize("delegated", [False, True])
async def test_verified_recovery_can_be_cited_without_repeating_the_action(tmp_path, exposed, delegated):
    model = MockLLM(
        sequential_responses=[tool_call("price").model_dump(exclude_none=True), "Verified [cite:shop.price]."]
    )
    path = tmp_path / "runs.db"
    shop = Agent(name="shop", llm=model, durability=None if delegated else path, expose_tool_results=exposed)
    calls = []

    @shop.tool(validate_output=True)
    def price() -> str:
        calls.append("price")
        return 77

    agent = shop
    if delegated:
        request = agent_call("shop", "get price").model_dump(exclude_none=True)
        lead_model = MockLLM(sequential_responses=[request, "Checked [cite:shop.price]."])
        agent = Agent(name="lead", subagents=[shop], llm=lead_model, durability=path)
    failed = await agent.start_run("quote").result()
    (original,) = failed.tool_evidence
    root_id = failed.report.context.run_id
    assert original.outcome == "failed" and not failed.evidence
    if delegated:
        with pytest.raises(DurableExecutionError, match="child run ID"):
            agent.reconcile(root_id, original.parent_action_id, result=77)
    with pytest.raises(ToolOutputError):
        agent.reconcile(original.run_id, original.action_id, result=77)
    agent.reconcile(original.run_id, original.action_id, result="verified-price")
    if delegated:
        with pytest.raises(DurableExecutionError, match="child run ID"):
            agent.reconcile(root_id, original.parent_action_id, result="overwrite")
    report = RunReport.from_task(await agent.resume_task(root_id))
    saved = RunReport.from_dict(json.loads(json.dumps(report.to_dict())))
    assert calls == ["price"] and any(event.type == "action.failed" for event in saved.events)
    (receipt,) = saved.tool_evidence
    (citation,) = saved.citations
    assert receipt.reconciled and citation.reconciled and not saved.unresolved_citations
    assert receipt.action_id == citation.action_id == original.action_id
    assert receipt.result_omitted is not exposed
    assert receipt.result == ("verified-price" if exposed else None)
    assert ("verified-price" in json.dumps(saved.to_dict())) is exposed


@pytest.mark.asyncio
async def test_one_shot_repair_cannot_repeat_execution_or_turn_failure_into_retry():
    calls = []

    async def repair(value):
        calls.append("repair")
        return int(value)

    agent = Agent(name="meter")

    @agent.tool(validate_output=True, repair_output=repair)
    def read() -> int:
        calls.append("read")
        return "7"

    assert await agent.call_tool("read") == 7
    with pytest.raises(ValueError, match="output_repairs"):
        Agent.from_dict(agent.to_dict())
    assert Agent.from_dict(agent.to_dict(), output_repairs={"read": repair}).tools["read"].repair_output is repair
    # Fixtures represent the final result. No application repair callback is run.
    result = await Simulation(agent, script=[tool_call("read"), "ok"]).mock_tool("read", returns="7").run("get")
    result.assert_failed()
    result.assert_tool_outcomes("read", "failed")
    assert calls == ["read", "repair"]

    def broken(value):
        calls.append("broken")
        return value

    with pytest.raises(ToolOutputError):
        await Tool.from_callable(reading, validate_output=True, repair_output=broken)()
    assert calls.count("broken") == 1


@pytest.mark.asyncio
async def test_prepared_execution_validates_the_authorized_return():
    async def execute(_execution):
        return "invalid"

    def prepare(args, _context):
        return RunAction(kind="tool.call", name="reading", payload={"arguments": args})

    tool = PreparedTool(reading, prepare=prepare, execute=execute, capabilities=(), validate_output=True)
    result = await Agent(name="meter", tools=[tool]).start_run(Task.create_tool_call("reading", {})).result()
    assert result.status == "failed"
    assert result.tool_evidence[0].error["code"] == "invalid_tool_output"


@pytest.mark.asyncio
async def test_reloading_a_prepared_tool_never_dispatches_its_signature():
    calls = []

    def prepare(args, context):
        calls.append("prepare")
        return RunAction(kind="meter.read", name="sample", payload={"arguments": args})

    async def execute(execution):
        calls.append("execute")
        return 7

    def make(checked):
        return PreparedTool(
            reading, prepare=prepare, execute=execute, capabilities=("meter.read",), validate_output=checked
        )

    tool = make(checked=True)
    data = json.loads(json.dumps(Agent(name="meter", tools=[tool]).to_dict()))
    assert "func_path" not in data["tools"][0]
    with pytest.raises(ValueError, match="Reconnect tool"):
        Agent.from_dict(data)
    with pytest.raises(ValueError, match="contract"):
        Agent.from_dict(data, tools=[make(checked=False)])
    restored = Agent.from_dict(data, tools=[tool])
    assert await restored.call_tool("reading") == 7
    assert calls == ["prepare", "execute"]


@pytest.mark.asyncio
@pytest.mark.parametrize("authorized", [False, True])
async def test_custom_executors_cannot_bypass_the_registered_contract(authorized):
    calls = []

    class AuthorizedTool(Tool):
        async def execute_authorized(self, execution):
            calls.append("execute")
            return "7"

    class CustomTool(Tool):
        async def __call__(self, **kwargs):
            calls.append("execute")
            return "7"

    def repair(value):
        calls.append("repair")
        return int(value)

    cls = AuthorizedTool if authorized else CustomTool
    tool = cls.from_callable(reading, validate_output=True)
    model = MockLLM(sequential_responses=[tool_call("reading").model_dump(exclude_none=True), "done"])
    agent = Agent(name="meter", tools=[tool], llm=model)
    with pytest.raises(ToolOutputError):
        await agent.call_tool("reading")
    for request in ("read", Task.create_tool_call("reading", {})):
        result = await agent.start_run(request).result()
        assert result.error["code"] == "invalid_tool_output" and not result.evidence
    checked = cls.from_callable(reading, validate_output=True, repair_output=repair)
    assert await Agent(name="meter", tools=[checked]).call_tool("reading") == 7
    assert calls == ["execute"] * 4 + ["repair"]


def test_incomplete_or_unsupported_contracts_fail_before_invocation():
    with pytest.raises(ValueError, match="concrete"):
        Tool.from_callable(lambda: None, validate_output=True)
    with pytest.raises(ValueError, match="unsupported"):
        Tool.from_callable(reading, output_schema={"type": "integer", "not": {"const": 0}}, validate_output=True)
    with pytest.raises(ValueError, match="repair_output"):
        Tool.from_callable(reading, repair_output=int)


@pytest.mark.parametrize(
    "schema",
    [
        {},
        {"type": "unsupported"},
        {"type": "object", "properties": []},
        {"type": "object", "required": [1]},
        {"type": "array", "items": 1},
        {"type": "number", "minimum": "0"},
        {"type": "string", "maxLength": -1},
        {"enum": []},
    ],
)
def test_malformed_output_schemas_fail_at_registration(schema):
    with pytest.raises(ValueError, match="output"):
        Tool.from_callable(reading, output_schema=schema, validate_output=True)


@pytest.mark.asyncio
async def test_refs_preserve_sibling_constraints_and_recursive_schemas_fail_cleanly():
    schema = {"$defs": {"quantity": {"type": "integer", "minimum": 2}}, "$ref": "#/$defs/quantity"}
    for extra in ({"maximum": 3}, {"minimum": 6}):
        with pytest.raises(ToolOutputError):
            await Tool.from_callable(lambda: 4, output_schema={**schema, **extra}, validate_output=True)()
    with pytest.raises(ValueError, match="unsupported"):
        Tool.from_callable(reading, output_schema={**schema, "not": {"const": 1}}, validate_output=True)
    with pytest.raises(ValueError, match="Recursive"):
        recursive = {"$ref": "#/$defs/node", "$defs": {"node": {"$ref": "#/$defs/node"}}}
        Tool.from_callable(reading, output_schema=recursive, validate_output=True)


@pytest.mark.asyncio
async def test_nested_contracts_preserve_required_keys_and_json_equality():
    schema = {"item": {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}}
    with pytest.raises(ToolOutputError, match="count"):
        await Tool.from_callable(lambda: {"item": {}}, output_schema=schema, validate_output=True)()
    for value in ({"count": True}, {"count": False}):
        with pytest.raises(ToolOutputError):
            await Tool.from_callable(
                lambda value=value: value, output_schema={"enum": [{"count": 0}, {"count": 1}]}, validate_output=True
            )()
    assert await Tool.from_callable(lambda: 1, output_schema={"enum": [1.0]}, validate_output=True)() == 1


@pytest.mark.asyncio
async def test_validation_does_not_consume_a_generator_and_sync_repair_uses_worker():
    stream = (item for item in [1, 2])
    with pytest.raises(ToolOutputError, match="iterator"):
        await Tool.from_callable(lambda: stream, output_schema=list[int], validate_output=True)()
    with pytest.raises(ToolOutputError, match="iterator"):
        await Tool.from_callable(lambda: {"items": [stream]}, output_schema=dict, validate_output=True)()
    with pytest.raises(ToolOutputError, match="finite"):
        await Tool.from_callable(lambda: {"items": [float("inf")]}, output_schema=dict, validate_output=True)()
    assert list(stream) == [1, 2]
    threads = []

    def repair(value):
        threads.append(threading.get_ident())
        raise RuntimeError("private repair detail")

    tool = Tool.from_callable(reading, sync_execution="thread", validate_output=True, repair_output=repair)
    with pytest.raises(ToolOutputError, match="repair failed") as error:
        await tool()
    assert len(threads) == 1 and threads[0] != threading.get_ident()
    assert "private repair detail" not in str(error.value)


@pytest.mark.parametrize("fixture", [{"returns": "bad"}, {"raises": ToolOutputError("reading", "bad format")}])
def test_delegated_contract_failure_stops_parent_and_keeps_worker_receipt(fixture):
    worker = Agent(name="meter", tools=[Tool.from_callable(reading, validate_output=True)])
    parent = Agent(name="lead", subagents=[worker])
    sim = Simulation(parent, script=[agent_call("meter", tool_call("reading")), "Done [cite:meter.reading]."])
    result = sim.mock_tool("reading", agent="meter", **fixture).sync.run("measure")
    result.assert_failed()
    assert result.error["code"] == "invalid_tool_output" and result.error["tool"] == "reading"
    (receipt,) = result.tool_evidence
    assert receipt.agent_name == "meter" and receipt.outcome == "failed"
    assert receipt.error["code"] == "invalid_tool_output"
    assert not result.evidence and not result.citations


def test_doctor_checks_builtins_and_named_agent_without_calling_tools(monkeypatch, capsys):
    module = ModuleType("contract_app")
    agent = Agent(name="station", tools=[reading])
    calls = []

    @agent.tool
    def incomplete(something):
        calls.append(something)

    module.agent = agent
    module.make_agent = lambda: agent
    module.incomplete = incomplete
    monkeypatch.setitem(sys.modules, module.__name__, module)
    for target in ("agent", "make_agent"):
        assert cli(["doctor", "--tools", f"contract_app:{target}", "--json"]) == 0
        checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
        assert checks["tool reading"]["status"] == "ok"
        issue = checks["tool incomplete"]
        assert issue["status"] == "warn"
        assert "description" in issue["detail"] and "something" in issue["detail"] and "return" in issue["detail"]
    assert not calls
    assert cli(["doctor", "--tools", "contract_app:incomplete", "--json"]) == 1
    assert "owns this tool" in capsys.readouterr().out
    assert cli(["doctor", "--tools"]) == 0
    assert "tool calculator" in capsys.readouterr().out
    assert cli(["doctor", "--tools", "contract_app:missing", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"

    async def make_async():
        return agent

    module.async_factory = make_async
    assert cli(["doctor", "--tools", "contract_app:async_factory", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"


def test_doctor_loads_local_modules_without_polluting_json_or_import_path(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "shop_diagnostic.py").write_text(
        "from protolink import Agent\nprint('startup')\nshop = Agent(name='shop')\n"
        "@shop.tool(validate_output=True)\ndef stock() -> int:\n    '''Read count.'''\n    raise AssertionError\n"
    )
    if sys.flags.safe_path:
        # In isolated mode only explicitly importable modules are eligible.
        assert cli(["doctor", "--tools", "shop_diagnostic:shop", "--json"]) == 1
        output = capsys.readouterr()
        assert "ModuleNotFoundError" in output.out and "startup" not in output.err
        monkeypatch.syspath_prepend(str(tmp_path))
    before = list(sys.path)
    try:
        assert cli(["doctor", "--tools", "shop_diagnostic:shop", "--json"]) == 0
        output = capsys.readouterr()
        assert "startup" in output.err
        check = json.loads(output.out)["checks"][-1]
        assert check["name"] == "tool stock" and check["metadata"]["validate_output"]
        assert sys.path == before
    finally:
        sys.modules.pop("shop_diagnostic", None)
