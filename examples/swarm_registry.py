"""Use a registry worker from a local swarm without opening a network port.

Run ``python examples/swarm_registry.py`` from an installed checkout. The model
is scripted, but discovery, delegation and the shipping lookup all run for real.
"""

import asyncio
import json
from typing import Any

from protolink import Agent, AgentGroup, Swarm
from protolink.discovery import Registry
from protolink.llms import MockLLM
from protolink.llms.history import ConversationHistory


def lookup(zone: str) -> int:
    """Return the sample shipping fee in euros for a delivery zone."""
    return {"local": 5, "regional": 12}[zone]


def reply(history: ConversationHistory, _system: str) -> str | dict[str, Any]:
    """Request a quote, then read the fee from the worker's tool output."""
    last = history.messages[-1]
    if last["role"] == "user":
        return {
            "type": "agent_call",
            "agent": "rates",
            "action": "tool_call",
            "tool": "lookup",
            "args": {"zone": "regional"},
        }
    fee = json.loads(last["content"])["result"]["result"]
    return f"Regional shipping costs €{fee}."


async def main() -> None:
    """Ask the lead to use a named worker and inspect the resulting receipt."""
    registry = Registry(url="runtime://shipping-registry", transport="runtime", verbosity=0)
    rates = Agent(name="rates", transport="runtime", tools=[lookup], verbosity=0)
    lead = Agent(name="lead", transport="runtime", llm=MockLLM(response_callback=reply), verbosity=0)

    # In production the registry and worker can already be running elsewhere.
    async with AgentGroup([rates], registry=registry, own_registry=True):
        swarm = Swarm([lead], registry=registry, remote=["rates"])
        peers = await swarm.discover(agent="lead", skill="lookup")
        print("Shipping providers", [card.name for card in peers])

        run = swarm.start_run("How much does regional shipping cost?")
        result = await run.result()
        assert result.status == "completed", result.error
        assert result.output == "Regional shipping costs €12."
        (receipt,) = result.tool_evidence
        print(f"{receipt.agent_name}.{receipt.tool_name} returned {receipt.result}")
        print(result.output)


if __name__ == "__main__":
    asyncio.run(main())
