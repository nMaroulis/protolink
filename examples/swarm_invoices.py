"""Route unmatched invoices to a purchasing specialist without issuing payments.

Run python examples/swarm_invoices.py offline. A batch import creates the
work. A scripted coordinator dispatches only assigned items and sends any
mismatch to a person. All amounts are integer cents in the same currency.
"""

import json
from typing import Any

from protolink import Agent, Swarm, SwarmBudget
from protolink.llms import MockLLM
from protolink.llms.history import ConversationHistory

INVOICES = {"inv-10": ("po-7", 14500), "inv-11": ("po-9", 9900)}
PURCHASE_ORDERS = {"po-7": 14500, "po-9": 9500}


def compare_invoice(invoice_id: str) -> dict[str, Any]:
    """Look up the referenced order and compare its amount against the invoice."""
    order_id, amount = INVOICES[invoice_id]
    expected = PURCHASE_ORDERS.get(order_id)
    return {
        "invoice": invoice_id,
        "order": order_id,
        "matches": expected == amount,
        "difference": None if expected is None else amount - expected,
    }


def check(history: ConversationHistory, _system: str) -> dict[str, Any]:
    """Resolve the invoice from the actual task rather than a fixed batch position."""
    last = history.messages[-1]
    if last["role"] == "user":
        return {"type": "tool_call", "tool": "compare_invoice", "args": {"invoice_id": last["content"]}}
    return json.loads(last["content"])["result"]


def coordinate(history: ConversationHistory, _system: str) -> dict[str, Any]:
    """Dispatch one assignment at a time using the version returned by the board."""
    if history.messages[-1]["role"] == "user":
        return {"type": "tool_call", "tool": "swarm_tasks", "args": {}}

    # Keep the initial work list and update it from each dispatch receipt.
    jobs = {}
    for message in history.messages[1:]:
        if message["role"] == "system":
            observation = json.loads(message["content"])
            result = observation["result"]
            if observation["tool"] == "swarm_tasks":
                jobs.update({job["id"]: job for job in result})
            else:
                jobs[result["id"]] = result

    exceptions = []
    for job in jobs.values():
        if job["status"] == "assigned" and job["creator"] == "coordinator":
            return {
                "type": "tool_call",
                "tool": "swarm_dispatch_task",
                "args": {"task_id": job["id"], "expected_version": job["version"]},
            }
        if job["status"] == "completed":
            comparison = json.loads(job["result"])
            if not comparison["matches"]:
                exceptions.append(comparison["invoice"])
    return {"human_review": exceptions}


def main() -> None:
    """Import a batch, reroute one blocked item and audit the completed comparisons."""
    team = Swarm(
        [
            Agent(name="coordinator", llm=MockLLM(response_callback=coordinate), verbosity=0),
            Agent(name="purchasing", llm=MockLLM(response_callback=check), tools=[compare_invoice], verbosity=0),
        ],
        routes={"coordinator": ["purchasing"]},
        tasks=True,
        budget=SwarmBudget(max_total_tokens=50_000),
    )
    batch = "batch-052"
    board = team.board(batch)
    for invoice in INVOICES:
        board.create(invoice, creator=team.leader, assignee="purchasing", task_id=invoice)

    # A previous import process had claimed this invoice and needed the order feed.
    # Demonstrate the same recovery path without repeating a completed comparison.
    claim = board.claim("inv-11", "purchasing")
    blocked = board.block(claim.id, "purchasing", "Awaiting order export", expected_version=claim.version)
    board.assign(blocked.id, "purchasing", actor=team.leader, expected_version=blocked.version)

    with team.bind() as tracker:
        answer = team.sync.invoke_typed("Check the batch.", dict[str, list[str]], session_id=batch)
        assert tracker is not None
        print("Model calls", tracker.usage.llm_calls)
    assert answer == {"human_review": ["inv-11"]}
    for item in board.list():
        assert item.status == "completed" and isinstance(item.result, str)
        print(item.id, [entry.status for entry in board.history(item.id)], json.loads(item.result))
    print("Pending human review", answer["human_review"])


if __name__ == "__main__":
    main()
