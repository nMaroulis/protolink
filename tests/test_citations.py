"""References derive from completed run receipts and survive report export."""

import json

import pytest

from protolink import (
    Agent,
    Artifact,
    EvidenceRef,
    Knowledge,
    Message,
    Part,
    RedactionPolicy,
    RunCitation,
    RunEvent,
    RunReport,
    SearchHit,
    Swarm,
    Task,
    ToolRejectedError,
)
from protolink.llms import MockLLM
from protolink.testing import Simulation, agent_call, tool_call


def stock(sku: str) -> int:
    """Read one count."""
    return 7


def test_unique_refs_and_action_and_artifact_aliases_round_trip():
    answer = "Only seven remain [cite:shop.stock] [cite:agent:reviewer]."
    sim = Simulation(
        Agent(name="shop", tools=[stock]),
        script=[tool_call("stock", sku="mug"), agent_call("reviewer", "check"), answer],
    )
    result = sim.mock_tool("stock", returns=7).mock_agent("reviewer", returns="ok").sync.run("check")
    assert result.output == answer
    assert not result.unresolved_citations
    first, second = result.citations
    assert isinstance(first, RunCitation) and isinstance(result.evidence[0], EvidenceRef)
    assert first.claim == second.claim == "Only seven remain"
    assert first.artifact_id and first.action_id == result.tool_evidence[0].action_id
    assert second.agent_name == "reviewer" and second.tool_name is None
    stored = RunReport.from_dict(json.loads(json.dumps(result.report.to_dict())))
    assert stored.citations == result.citations
    assert stored.evidence == result.evidence
    task = Task.from_dict(stored.final_task)
    task.get_last_part().content = (
        f"Seven [cite:action:{first.action_id}]. Verified [cite:artifact:{first.artifact_id}]."
    )
    data = stored.to_dict()
    data["final_task"] = task.to_dict()
    by_id = RunReport.from_dict(data)
    assert [c.claim for c in by_id.citations] == ["Seven", "Verified"]
    assert all(c.label == "shop.stock" for c in by_id.citations)


@pytest.mark.asyncio
async def test_delegated_receipts_keep_worker_identity_and_nested_action_links():
    worker = Agent(name="warehouse", tools=[stock])
    parent = Agent(name="shop", subagents=[worker])
    parent.add_worker_tool("warehouse", name="lookup", tool="stock")
    sim = Simulation(
        parent,
        script=[
            agent_call("warehouse", tool_call("stock", sku="tea")),
            tool_call("lookup", sku="mug"),
            "Ambiguous [cite:warehouse.stock]. Seven [cite:warehouse.stock#2]. Unknown [cite:shop.lookup].",
        ],
    )
    result = await sim.mock_tool("stock", agent="warehouse", returns=7).run("count")
    (citation,) = result.citations
    assert citation.claim == "Seven"
    assert citation.agent_name == "warehouse" and citation.tool_name == "stock"
    assert citation.action_id == result.tool_evidence[1].action_id
    assert citation.run_id != result.report.context.run_id and citation.parent_action_id == citation.delegation_id
    assert citation.artifact_id in {a.id for a in result.task.artifacts}
    assert result.unresolved_citations == ("[cite:warehouse.stock]", "[cite:shop.lookup]")


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated", [False, True])
async def test_knowledge_uses_ranked_opaque_source_ids_without_exposing_passages(delegated):
    def retrieve(query):
        return [SearchHit(text="private passage", source="private/path.md")]

    step = tool_call("search_guide", query="help")
    if delegated:
        step = agent_call("library", step)
    model = MockLLM(
        sequential_responses=[
            step.model_dump(exclude_none=True),
            "Seven days [cite:library.search_guide/1]. More [cite:library.search_guide/2].",
        ]
    )
    library = Agent(
        name="library",
        knowledge=Knowledge(retrieve, name="guide"),
        llm=None if delegated else model,
        expose_tool_results=True,
    )
    root = Agent(name="shop", subagents=[library], llm=model, expose_tool_results=True) if delegated else library
    result = await root.start_run("help").result()
    (citation,) = result.citations
    assert citation.agent_name == "library" and citation.rank == 1 and citation.source_id.startswith("source_")
    assert result.unresolved_citations == ("[cite:library.search_guide/2]",)
    data = json.dumps(result.report.to_dict())
    assert "private/path.md" not in data and "private passage" not in data
    assert RunReport.from_dict(json.loads(data)).citations == result.citations


@pytest.mark.asyncio
async def test_swarm_publication_is_versioned_and_independent_of_future_memory():
    lead = Agent(
        name="lead",
        llm=MockLLM(
            sequential_responses=[
                {"type": "tool_call", "tool": "swarm_publish", "args": {"key": "count", "value": 7}},
                "Seven [cite:memory:count@1]. Fabricated [cite:memory:count@2].",
            ]
        ),
    )
    team = Swarm([lead, Agent(name="helper", llm="mock")], memory="shared")
    result = await team.start_run("store", session_id="test").result()
    team.memory.scope("test").publish("count", 8, author="helper")
    (citation,) = result.citations
    assert (citation.agent_name, citation.memory_key, citation.memory_version) == ("lead", "count", 1)
    assert result.unresolved_citations == ("[cite:memory:count@2]",)


@pytest.mark.asyncio
async def test_ordinary_tool_cannot_supply_a_shared_memory_reference_by_name():
    model = MockLLM(
        sequential_responses=[
            tool_call("swarm_publish").model_dump(exclude_none=True),
            "Unpublished [cite:memory:count@1].",
        ]
    )
    agent = Agent(name="solo", llm=model)

    @agent.tool(capabilities=["swarm.memory.write"])
    def swarm_publish():
        return {"key": "count", "version": 1}

    result = await agent.start_run("test").result()
    assert result.evidence[0].memory_key is None
    assert result.unresolved_citations == ("[cite:memory:count@1]",)


@pytest.mark.asyncio
async def test_rejected_calls_and_model_prose_do_not_create_evidence():
    agent = Agent(name="shop", tools=[stock])
    result = (
        await Simulation(agent, script=[tool_call("stock", sku="mug"), "Unavailable [cite:shop.stock]."])
        .mock_tool("stock", raises=ToolRejectedError("closed"))
        .run("Check")
    )
    assert not result.evidence and not result.citations
    assert result.unresolved_citations == ("[cite:shop.stock]",)
    raw = (
        await Simulation(agent)
        .mock_tool("stock", returns="Seven [cite:shop.stock]")
        .run(Task.create_tool_call("stock", {"sku": "tea"}))
    )
    assert raw.evidence and not raw.citations
    no_markers = await Simulation(agent, script=["I checked stock."]).run("[cite:shop.stock]")
    assert not no_markers.citations and not no_markers.unresolved_citations


def test_citations_only_read_the_redacted_answer_and_ignore_duplicate_events():
    sim = Simulation(
        Agent(name="shop", tools=[stock]), script=[tool_call("stock", sku="mug"), "Private marker [cite:shop.stock]"]
    )
    result = sim.mock_tool("stock", returns=7).sync.run("check")
    report = result.report.redacted(RedactionPolicy(sensitive_values=frozenset({"Private marker"})))
    assert report.citations[0].claim == "[REDACTED]"
    replay = RunReport.from_events([*report.events, *report.events], final_task=report.final_task)
    assert replay.citations == report.citations
    assert not RunReport().citations


@pytest.mark.parametrize("replacement", ["[REDACTED]", "masked"])
def test_redaction_cannot_turn_two_calls_into_one_citable_action(tmp_path, replacement):
    from protolink import SQLiteRunStore

    sim = Simulation(
        Agent(name="shop", tools=[stock]),
        script=[
            tool_call("stock", sku="tea"),
            tool_call("stock", sku="mug"),
            tool_call("stock", sku="cup"),
            "One [cite:shop.stock]. Two [cite:shop.stock#2].",
        ],
    )
    result = sim.mock_tool("stock", returns=7).sync.run("check")
    assert [c.claim for c in result.citations] == ["Two"]
    policy = RedactionPolicy(sensitive_keys=frozenset({"action_id", "event_id"}), replacement=replacement)
    store = SQLiteRunStore(tmp_path / "reports.db", redaction_policy=policy)
    store.save_report(result.report)
    for report in (result.report.redacted(policy), store.get_report(result.report.context.run_id)):
        assert not report.evidence and not report.citations
        assert report.unresolved_citations == ("[cite:shop.stock]", "[cite:shop.stock#2]")
    # Masking only the first pair must not renumber a later call as #1 or #2.
    partial = RedactionPolicy(sensitive_values=frozenset(ref.action_id for ref in result.evidence[:2]))
    assert not result.report.redacted(partial).citations


def test_ambiguous_identifiers_do_not_link_unrelated_artifacts():
    def completion(run, worker):
        # Older envelopes can carry the action ID only inside the payload.
        return RunEvent(
            type="action.completed",
            run_id=run,
            agent_name=worker,
            payload={"action": {"kind": "tool.call", "name": "stock", "action_id": "shared"}},
        )

    task = Task.create_infer("check")
    task.begin()
    task.add_artifact(Artifact(id="record", action_id="shared", kind="action_result"))
    task.add_artifact(Artifact(parts=[Part.infer_output(content="Seven [cite:a.stock] [cite:artifact:record].")]))
    task.update_state("completed")
    report = RunReport.from_events([completion("one", "a")], final_task=task.to_dict())
    assert [c.artifact_id for c in report.citations] == ["record", "record"]
    mixed = RunReport.from_events([*report.events, completion("two", "b")], final_task=task.to_dict())
    assert mixed.citations[0].agent_name == "a" and mixed.citations[0].artifact_id is None
    assert mixed.unresolved_citations == ("[cite:artifact:record]",)
    data = task.to_dict()
    data["artifacts"].insert(0, {**data["artifacts"][0], "id": "second"})
    assert RunReport.from_events(report.events, final_task=data).evidence[0].artifact_id is None
    # Two artifacts may also share an ID after redaction, even with only one
    # completed tool. The name still resolves but the artifact alias cannot.
    data["artifacts"][0].update(id="record", action_id="unrelated")
    duplicate = RunReport.from_events(report.events, final_task=data)
    assert duplicate.citations[0].artifact_id is None
    assert duplicate.unresolved_citations == ("[cite:artifact:record]",)


@pytest.mark.parametrize("kind", ["result", "preview", "diagnostic", "action_result"])
@pytest.mark.parametrize("part_type", ["text", "infer_output"])
def test_only_final_result_artifacts_supply_answer_text(kind, part_type):
    answer = "Available [cite:shop.stock]. Unknown [cite:missing]."
    task = Task.create_infer("check")
    task.begin()
    task.add_artifact(Artifact(kind=kind, parts=[Part(type=part_type, content=answer)]))
    task.update_state("completed")
    event = RunEvent(type="action.completed", action_id="one", agent_name="shop", payload={"tool": "stock"})
    report = RunReport.from_events([event], final_task=task.to_dict())
    if kind == "result":
        assert [c.claim for c in report.citations] == ["Available"]
        assert report.unresolved_citations == ("[cite:missing]",)
    else:
        assert not report.citations and not report.unresolved_citations


@pytest.mark.parametrize("role", ["agent", "assistant", "user", "system", "tool"])
def test_only_agent_messages_can_supply_answer_citations(role):
    task = Task.create_infer("check")
    task.begin()
    task.add_message(Message(role=role).add_text("Available [cite:shop.stock]."))
    task.update_state("completed")
    event = RunEvent(type="action.completed", action_id="one", agent_name="shop", payload={"tool": "stock"})
    report = RunReport.from_events([event], final_task=task.to_dict())
    assert bool(report.citations) == (role in {"agent", "assistant"})
    assert not report.unresolved_citations


def test_claimless_truncated_and_request_markers_cannot_create_citations():
    sim = Simulation(
        Agent(name="shop", tools=[stock]),
        script=[tool_call("stock", sku="mug"), "Seven [cite:shop.stock]. [cite:shop.stock] Eight [cite:shop.stock"],
    )
    result = sim.mock_tool("stock", returns=7).sync.run("check")
    assert [c.claim for c in result.citations] == ["Seven"]
    assert result.unresolved_citations == ("[cite:shop.stock]", "[cite:shop.stock")
    task = Task.create(Message(role="user", parts=[Part.infer_output(content="Eight [cite:shop.stock]")]))
    task.begin()
    task.update_state("completed")
    assert not RunReport.from_events(result.report.events, final_task=task.to_dict()).citations


@pytest.mark.asyncio
async def test_explicit_worker_consultation_keeps_the_native_action_and_result_artifact():
    worker = Agent(name="reviewer", llm=MockLLM(sequential_responses=["approved"]))
    parent = Agent(name="lead", subagents=[worker])
    parent.add_worker_tool("reviewer", name="consult")
    result = await parent.start_run(Task.create_tool_call("consult", {"task": "check"})).result()
    (ref,) = result.evidence
    assert ref.label == "agent:reviewer" and ref.tool_name is None
    assert ref.artifact_id == result.task.artifacts[-1].id
    assert ref.action_id == result.task.artifacts[-1].action_id
    assert not result.tool_evidence
