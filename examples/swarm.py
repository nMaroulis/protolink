"""Check a shipment with three local agents and one shared run budget.

Run ``python examples/swarm.py`` from an installed checkout. The two scripted
models read real delegation results. No credentials or servers are needed.
"""

import asyncio
import json
from typing import Any

from protolink import Agent, RunBudget, Swarm
from protolink.llms import MockLLM
from protolink.llms.history import ConversationHistory


def stock(sku: str) -> int:
    """Return the number of units available to ship today."""
    return {"mug": 7, "bottle": 14}.get(sku, 0)


def support_reply(history: ConversationHistory, _system: str) -> str | dict[str, Any]:
    """Ask the planner, then pass its finding to the customer."""
    last = history.messages[-1]
    if last["role"] == "user":
        return {"type": "agent_call", "agent": "planner", "action": "infer", "prompt": last["content"]}
    finding = json.loads(last["content"])["result"]
    return f"Thanks for checking. {finding}"


def planner_reply(history: ConversationHistory, _system: str) -> str | dict[str, Any]:
    """Script the request for ten mugs and compare it with actual inventory."""
    last = history.messages[-1]
    if last["role"] == "user":
        return {
            "type": "agent_call",
            "agent": "warehouse",
            "action": "tool_call",
            "tool": "stock",
            "args": {"sku": "mug"},
        }
    # A delegated tool returns a ToolOutput envelope inside the agent result.
    available = json.loads(last["content"])["result"]["result"]
    if available >= 10:
        return "We can ship all 10 mugs today."
    return f"We can ship {available} mugs today. The remaining {10 - available} need a restock."


async def main() -> None:
    """Restrict the routes, inspect discovery and watch one run end to end."""
    support = Agent(name="support", llm=MockLLM(response_callback=support_reply), verbosity=0)
    planner = Agent(name="planner", llm=MockLLM(response_callback=planner_reply), verbosity=0)
    warehouse = Agent(name="warehouse", tools=[stock], verbosity=0)
    swarm = Swarm(
        [support, planner, warehouse],
        routes={"support": ["planner"], "planner": ["warehouse"]},
    )
    for name in swarm.agents:
        peers = await swarm.discover(agent=name)
        print(name, "can consult", [card.name for card in peers])

    handle = swarm.start_run("Can you ship 10 mugs today?", budget=RunBudget(max_llm_calls=4, max_tool_calls=1))
    async for event in handle.presentation_events():
        if event.type in {"consultation", "tool"} and event.status == "started":
            print(event.agent_name, "called", event.name)
    result = await handle.result()
    assert result.status == "completed", result.error
    assert len(result.tool_evidence) == 1
    assert result.tool_evidence[0].tool_name == "stock"
    assert result.tool_evidence[0].outcome == "completed"
    assert "ship 7 mugs" in result.output
    print(result.output)


if __name__ == "__main__":
    asyncio.run(main())
