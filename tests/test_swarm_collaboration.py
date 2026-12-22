"""Model-facing shared work is scoped to the run, its routes and its policies."""

import asyncio
import json

import pytest

from protolink import ActionDeniedError, Agent, CapabilityPolicy, SharedMemory, Swarm
from protolink.llms import MockLLM
from protolink.storage import SQLiteStorage


def tool(name, **args):
    return {"type": "tool_call", "tool": name, "args": args}


def member(name, *turns, **options):
    return Agent(name=name, llm=MockLLM(sequential_responses=list(turns)), verbosity=0, **options)


def read(history, _system):
    last = history.messages[-1]
    if last["role"] == "user":
        return tool("swarm_read")
    return {"findings": json.loads(last["content"])["result"]}


@pytest.mark.asyncio
async def test_publications_follow_root_session_and_reopen_from_another_instance(tmp_path):
    path = str(tmp_path / "investigation.db")
    publish = tool("swarm_publish", key="retries", value={"count": 3}, evidence=["invoice-42"])
    worker = member("billing", publish, "done")
    lead = member("lead", {"type": "agent_call", "agent": "billing", "action": "infer", "prompt": "check"}, "ok")
    memory = SharedMemory(storage=SQLiteStorage(path))
    team = Swarm([lead, worker], memory=memory)
    result = await team.start_run("Check", session_id="case/1").result()
    assert result.status == "completed"
    assert [(item.agent_name, item.tool_name) for item in result.tool_evidence] == [("billing", "swarm_publish")]
    assert not lead.tools and not worker.tools
    assert not any(card.skills for card in await team.discover())
    reader = Agent(name="reader", llm=MockLLM(response_callback=read), verbosity=0)
    reopened = Swarm([reader], memory=SharedMemory(storage=SQLiteStorage(path)))
    first, second = await asyncio.gather(
        reopened.invoke("Inspect", session_id="case/1"), reopened.invoke("Inspect", session_id="case/2")
    )
    (finding,) = json.loads(first)["findings"]
    assert finding["author"] == "billing"
    assert finding["metadata"]["evidence"] == ["invoice-42"]
    assert finding["value"]["count"] == 3
    assert not json.loads(second)["findings"]


@pytest.mark.asyncio
async def test_default_invocations_do_not_share_findings_and_broadcast_has_one_workspace():
    writer = member(
        "writer", tool("swarm_publish", key="note", value=1), "ok", tool("swarm_publish", key="note", value=2), "ok"
    )
    reader = Agent(name="reader", llm=MockLLM(response_callback=read), verbosity=0)
    team = Swarm([writer, reader], memory="shared", routes={})
    assert await team.invoke("Write") == "ok"
    assert not json.loads(await team.invoke("Inspect", agent="reader"))["findings"]
    results = await team.broadcast("Process", max_concurrency=1, session_id="batch")
    assert results["writer"].status == results["reader"].status == "completed"
    assert json.loads(results["reader"].output)["findings"][0]["value"] == 2
    assert team.memory.scope("batch").read("note").author == "writer"
    assert not team.memory.list()


@pytest.mark.asyncio
async def test_claim_dispatch_authorization_and_native_evidence():
    lead = member("lead", tool("swarm_dispatch_task", task_id="delivery", expected_version=1), "done")
    worker = member("worker", "ship 7")
    team = Swarm([lead, worker], tasks=True)
    board = team.board("case")
    board.create("Check stock", creator="lead", assignee="worker", task_id="delivery")
    run = await team.start_run("dispatch", session_id="case").result()
    assert run.status == "completed"
    assert [item.status for item in board.history("delivery")] == ["assigned", "claimed", "completed"]
    assert board.get("delivery").result == "ship 7"
    assert [item["agent"] for item in run.task.metadata["subagent_runs"]] == ["worker"]
    assert [receipt.tool_name for receipt in run.tool_evidence] == ["swarm_dispatch_task"]


@pytest.mark.asyncio
async def test_dynamic_assignment_only_routes_to_reachable_peers():
    lead = member(
        "lead",
        tool("swarm_create_task", prompt="check", assignee="hidden"),
        tool("swarm_assign_task", task_id="review", assignee="worker", expected_version=1),
        "assigned",
    )
    worker = member(
        "worker",
        tool("swarm_claim_task", task_id="review", expected_version=1),
        tool("swarm_claim_task", task_id="review", expected_version=2),
        tool("swarm_finish_task", task_id="review", expected_version=3, result="OK"),
        "done",
    )
    team = Swarm([lead, worker, member("hidden")], tasks=True, routes={"lead": ["worker"]})
    board = team.board("case")
    board.create("Check spelling", creator="lead", task_id="review")
    assert await team.invoke("Assign", session_id="case") == "assigned"
    assert await team.invoke("Claim", agent="worker", session_id="case") == "done"
    (job,) = board.list()
    assert (job.creator, job.assignee, job.result, job.version) == ("lead", "worker", "OK", 4)


@pytest.mark.parametrize(
    ("capability", "action"),
    [
        ("swarm.memory.write", tool("swarm_publish", key="finding", value=5)),
        ("swarm.memory.read", tool("swarm_read")),
        ("swarm.tasks.write", tool("swarm_create_task", prompt="do it")),
        ("swarm.tasks.read", tool("swarm_tasks")),
    ],
)
def test_collaboration_tools_use_normal_capability_policies(capability, action):
    agent = member("lead", action, "should not get here", policy=CapabilityPolicy({capability: "deny"}))
    team = Swarm([agent], tasks=True)
    with pytest.raises(ActionDeniedError, match=capability):
        team.sync.invoke("Do work", session_id="case")
    assert not team.board("case").list()
    assert not team.memory.scope("case").list()


@pytest.mark.asyncio
async def test_stale_worker_cannot_finish_a_reassigned_dispatch():
    started, finish = asyncio.Event(), asyncio.Event()

    class Waiting(Agent):
        async def handle_task(self, task):
            started.set()
            await finish.wait()
            return await super().handle_task(task)

    worker = Waiting(name="worker", llm="mock", verbosity=0)
    lead = member("lead", tool("swarm_dispatch_task", task_id="review", expected_version=1), "done")
    team = Swarm([lead, worker, member("backup")], tasks=True)
    board = team.board("case")
    board.create("Check stock", creator="lead", assignee="worker", task_id="review")
    async with asyncio.timeout(3):
        handle = team.start_run("dispatch", session_id="case")
        await started.wait()
        changed = board.assign("review", "backup", actor="lead")
        finish.set()
        result = await handle.result()
    assert result.status == "failed"
    assert board.get("review") == changed


def test_tool_name_collision_preserves_the_original_tool():
    def swarm_publish():
        return "mine"

    agent = member("agent", "answer", tools=[swarm_publish])
    team = Swarm([agent], memory="shared")
    with pytest.raises(ValueError, match="conflicts"):
        team.sync.invoke("Check")
    assert agent.sync.call_tool("swarm_publish") == "mine"
    with pytest.raises(ValueError, match="tasks"):
        team.board("case")


def test_versioned_read_refreshes_after_a_write_within_one_inference():
    agent = member(
        "lead",
        tool("swarm_read", key="retries"),
        tool("swarm_publish", key="retries", value=5, expected_version=1),
        tool("swarm_read", key="retries", after_version=1),
        "done",
        expose_tool_results=True,
    )
    team = Swarm([agent], memory="shared")
    team.memory.scope("case").publish("retries", 3, author="import")
    assert team.sync.invoke("Update", session_id="case") == "done"
    observations = [json.loads(m["content"]) for m in agent.llm.history.messages[1:] if m["role"] == "system"]
    assert [item["result"]["value"] for item in observations if item["tool"] == "swarm_read"] == [3, 5]
