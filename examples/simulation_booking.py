"""Test a rejected booking and a corrected request without a provider or server.

Run python examples/simulation_booking.py from an installed checkout.
"""

from protolink import Agent, RunBudget, ToolRejectedError
from protolink.testing import Simulation, agent_call, tool_call


def reserve(slot: str) -> str:
    """Reserve one available appointment."""
    raise AssertionError("A test must never change the appointment calendar")


def main() -> None:
    calendar = Agent(name="calendar", tools=[reserve])
    concierge = Agent(name="concierge", subagents=[calendar])
    sim = Simulation(
        concierge,
        script=[
            agent_call("calendar", tool_call("reserve", slot="10:00")),
            agent_call("calendar", tool_call("reserve", slot="11:00")),
            "Booked 11:00.",
        ],
    )
    sim.mock_tool(
        "reserve",
        agent="calendar",
        args={"slot": "10:00"},
        raises=ToolRejectedError("Slot taken.", suggestion="Try 11:00."),
    )
    sim.mock_tool("reserve", agent="calendar", args={"slot": "11:00"}, returns="booking-7")

    result = sim.sync.run("Book 10:00 or 11:00.", budget=RunBudget(max_tool_calls=2))
    result.assert_completed(output="Booked 11:00.")
    result.assert_agent_called("calendar", tool="reserve")
    result.assert_tool_called("reserve", slot="11:00")
    result.assert_tool_outcomes("reserve", "rejected", "completed", agent="calendar")
    print(result.output)
    for receipt in result.tool_evidence:
        print(receipt.agent_name, receipt.tool_name, receipt.arguments, receipt.outcome)


if __name__ == "__main__":
    main()
