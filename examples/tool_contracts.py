"""Run python examples/tool_contracts.py and protolink doctor --tools examples.tool_contracts:shop."""

from protolink import Agent, ToolOutputError
from protolink.testing import Simulation, tool_call

shop = Agent(name="shop")
PRICES = {"mug": 12.50, "tea": "unavailable"}


@shop.tool(validate_output=True)
def get_price(product_id: str) -> float:
    """Look up a product's unit price in dollars."""
    return PRICES[product_id]


def main() -> None:
    print("Mug price", shop.sync.call_tool("get_price", product_id="mug"))
    try:
        shop.sync.call_tool("get_price", product_id="tea")
    except ToolOutputError as error:
        print(error.to_dict())
    else:
        raise AssertionError("Expected the invalid price to fail")

    simulation = Simulation(
        shop, script=[tool_call("get_price", product_id="mug"), "The mug costs $12.50 [cite:shop.get_price]."]
    )
    result = simulation.mock_tool("get_price", returns=12.50).sync.run("How much is a mug?")
    result.assert_completed()
    (citation,) = result.citations
    print(citation.claim, "→", citation.agent_name, citation.tool_name)
    assert citation.artifact_id and not result.unresolved_citations


if __name__ == "__main__":
    main()
