"""Investigate a spike in lost subscriptions across billing, product and support.

Run ``python examples/swarm_investigation.py`` offline. MockLLM scripts the
decisions. Tools analyze synthetic records joined by anonymous account ID.
"""

import asyncio
import json
from typing import Any

from protolink import Agent, Cooperative, Swarm, SwarmBudget
from protolink.llms import MockLLM
from protolink.llms.history import ConversationHistory

# Each monthly export contains the reason each account's subscription ended.
APRIL = {"A": "canceled", "B": "retries_exhausted"}
MAY = {
    "C": "canceled",
    "D": "retries_exhausted",
    "E": "retries_exhausted",
    "F": "retries_exhausted",
    "G": "retries_exhausted",
}
ACTIVE_DAYS_BEFORE_LOSS = {"C": 1, "D": 6, "E": 4, "F": 0, "G": 5}
TICKETS = {"C": "payment_failed", "D": "payment_failed", "G": "payment_failed"}


def lost_renewals() -> dict[str, Any]:
    """Compare losses and identify May accounts that exhausted payment retries."""
    return {
        "losses": [len(APRIL), len(MAY)],
        "previous_failures": list(APRIL.values()).count("retries_exhausted"),
        "accounts": [key for key, reason in MAY.items() if reason == "retries_exhausted"],
    }


def active_accounts(accounts: list[str] | None = None) -> list[str]:
    """Find accounts active in the seven days before losing access."""
    cohort = MAY if accounts is None else accounts
    return [key for key in cohort if ACTIVE_DAYS_BEFORE_LOSS[key] > 0]


def payment_tickets(accounts: list[str] | None = None) -> list[str]:
    """Find accounts that reported a payment failure."""
    cohort = MAY if accounts is None else accounts
    return [key for key in cohort if TICKETS.get(key) == "payment_failed"]


def billing(history: ConversationHistory, _system: str) -> dict[str, Any]:
    """Publish a cohort so the other specialists can repeat their checks on it."""
    last = history.messages[-1]
    if last["role"] == "user":
        return {"type": "tool_call", "tool": "lost_renewals", "args": {}}
    observation = json.loads(last["content"])
    if observation["tool"] == "lost_renewals":
        return {
            "type": "tool_call",
            "tool": "swarm_publish",
            "args": {"key": "renewals", "value": observation["result"], "evidence": ["April export", "May export"]},
        }
    return observation["result"]["value"]


def specialist(name: str, lookup) -> Agent:
    """Check all May losses first. On follow-up, use the cohort shared by billing."""

    def reply(history: ConversationHistory, _system: str) -> dict[str, Any]:
        last = history.messages[-1]
        if last["role"] == "user":
            if "swarm_read" in last["content"]:
                return {"type": "tool_call", "tool": "swarm_read", "args": {"key": "renewals"}}
            return {"type": "tool_call", "tool": lookup.__name__, "args": {}}
        observation = json.loads(last["content"])
        if observation["tool"] == "swarm_read":
            accounts = observation["result"]["value"]["accounts"]
            return {"type": "tool_call", "tool": lookup.__name__, "args": {"accounts": accounts}}
        return {"matches": observation["result"]}

    return Agent(name=name, llm=MockLLM(response_callback=reply), tools=[lookup], verbosity=0)


def findings(history: ConversationHistory) -> tuple[dict[str, Any], list[str], list[str]]:
    """Decode the cooperative strategy's peer results from the mock's user message."""
    evidence = json.loads(history.messages[-1]["content"].splitlines()[-1])
    first, follow_up = evidence["rounds"]
    return (
        json.loads(first["billing"]),
        json.loads(follow_up["product"])["matches"],
        json.loads(follow_up["support"])["matches"],
    )


def verify(history: ConversationHistory, _system: str) -> dict[str, Any]:
    """Reject a wrong total or any mismatch between the reported cohort and source records."""
    report, active, tickets = findings(history)
    expected = lost_renewals()
    cohort = expected["accounts"]
    approved = report == expected and active == active_accounts(cohort) and tickets == payment_tickets(cohort)
    feedback = "All records match." if approved else "Recheck the loss counts and account IDs against the exports."
    return {"approved": approved, "feedback": feedback}


def summarize(history: ConversationHistory, _system: str) -> str:
    """Explain the shift in counts while distinguishing observations from a causal claim."""
    report, active, tickets = findings(history)
    april, may = report["losses"]
    count = len(report["accounts"])
    return (
        f"We lost {may} subscriptions in May, up from {april} in April [cite:billing.lost_renewals]. "
        f"Losses after failed retries rose from {report['previous_failures']} to {count} [cite:memory:renewals@1]. "
        f"Of those {count} accounts, {len(active)} were recently active [cite:product.active_accounts#2]. "
        f"Another check found that {len(tickets)} reported payment failures [cite:support.payment_tickets#2]. "
        "Inspect the retry logs to find out why renewals failed."
    )


async def main() -> None:
    """Run a bounded investigation and inspect the source of the shared finding."""
    team = Swarm(
        [
            Agent(name="lead", llm=MockLLM(response_callback=summarize), verbosity=0),
            Agent(name="billing", llm=MockLLM(response_callback=billing), tools=[lost_renewals], verbosity=0),
            specialist("product", active_accounts),
            specialist("support", payment_tickets),
            Agent(name="verifier", llm=MockLLM(response_callback=verify), verbosity=0),
        ],
        strategy=Cooperative(max_rounds=2, require_verification=True, verifier="verifier"),
        tasks=False,  # Cooperative workers share findings. This investigation needs no task board.
        budget=SwarmBudget(max_total_tokens=100_000, max_concurrency=3),
    )
    session_id = "may-churn"
    result = await team.start_run("Why did we lose more subscriptions in May?", session_id=session_id).result()
    answer = result.output
    assert team.memory is not None
    finding = team.memory.scope(session_id).read("renewals")
    assert finding is not None and finding.author == "billing"
    assert "3 were recently active" in answer and "2 reported payment failures" in answer
    print(f"{finding.author} published {finding.key} version {finding.version} using", finding.metadata["evidence"])
    print(answer)
    assert not result.unresolved_citations
    assert len(result.citations) == 4
    for citation in result.citations:
        assert citation.artifact_id
        print(citation.claim, "→", citation.agent_name, citation.tool_name, citation.artifact_id)


if __name__ == "__main__":
    asyncio.run(main())
