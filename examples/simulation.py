"""Test a support agent offline. Run python examples/simulation.py with the base package."""

import asyncio
import json
from typing import Any

from protolink import Agent, EvaluationCase, Task, evaluate
from protolink.llms import MockLLM
from protolink.llms.history import ConversationHistory
from protolink.testing import Simulation, record_tools


def stock(sku: str) -> int:
    """Read the demo warehouse inventory."""
    return {"mug": 7}[sku]


def create_draft(body: str) -> str:
    """Save a reply in the drafts folder."""
    raise AssertionError("The simulation must not access the mailbox")


def send_email(body: str) -> str:
    """Deliver a reply to the customer."""
    raise AssertionError("The simulation must not send email")


def support(history: ConversationHistory, _system: str) -> str | dict[str, Any]:
    """Script the decisions while using the actual observations at each step."""
    last = history.messages[-1]
    if last["role"] == "user":
        return {"type": "tool_call", "tool": "stock", "args": {"sku": "mug"}}
    observation = json.loads(last["content"])
    result = observation["result"]
    if observation.get("tool") == "stock":
        if result == 0:
            return "Out of stock. Check the restock date before drafting."
        return {
            "type": "agent_call",
            "agent": "reviewer",
            "action": "infer",
            "prompt": f"Review this draft. We can ship {result} mugs today.",
        }
    if observation.get("agent") == "reviewer":
        return {"type": "tool_call", "tool": "create_draft", "args": {"body": result}}
    return f"Saved {result}."


async def main() -> None:
    agent = Agent(name="support", llm=MockLLM(response_callback=support), tools=[stock, create_draft, send_email])
    question = "Draft a reply to a customer who wants ten mugs. Do not send it."
    body = "We can ship seven mugs today. Three more will need a restock."

    sim = Simulation(agent)
    sim.mock_tool("stock", returns=7)
    sim.mock_agent("reviewer", prompt="Review this draft. We can ship 7 mugs today.", returns=body)
    sim.mock_tool("create_draft", args={"body": body}, returns="draft-1")

    result = await sim.run(question)
    result.assert_completed(output="Saved draft-1.")
    result.assert_agent_called("reviewer")
    result.assert_tool_called_once("create_draft", body=body)
    result.assert_tool_not_called("send_email")
    result.assert_call_order("stock", "reviewer", "create_draft")
    print(result.output)

    report = await evaluate(sim, [EvaluationCase("draft", question, expected="Saved draft-1.")])
    assert report.passed

    # Change just the inventory. Any attempt to contact the reviewer or
    # create a draft now fails, even if the final answer looks correct.
    sold_out = Simulation(agent).mock_tool("stock", returns=0)
    paused = await sold_out.run(question)
    paused.assert_completed(output="Out of stock. Check the restock date before drafting.")
    paused.assert_call_order("stock")
    print(paused.output)

    # Only this explicit lookup executes the inventory function. The recording
    # contains its arguments and return value, so review it before saving it.
    lookup = Task.create_tool_call("stock", {"sku": "mug"})
    live = await agent.start_run(lookup).result()
    fixtures = record_tools(live.report)
    replay = await Simulation(agent, fixtures=fixtures).run(Task.create_tool_call("stock", {"sku": "mug"}))
    replay.assert_completed(output=7)
    print("Recorded stock count", replay.output)


if __name__ == "__main__":
    asyncio.run(main())
