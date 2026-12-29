"""Completed tool evidence derived from the existing run-event stream."""

from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal

from protolink.core.events import RunEvent

_Outcome = Literal["completed", "rejected", "failed", "canceled"]
_TERMINAL_OUTCOMES: dict[str, _Outcome] = {
    "action.completed": "completed",
    "action.rejected": "rejected",
    "action.denied": "rejected",
    "action.failed": "failed",
    "action.canceled": "canceled",
}


@dataclass(frozen=True)
class ToolEvidence:
    """One terminal tool action, including actions performed by delegated agents.

    ``arguments`` contains validated inputs, or ``None`` when validation did not
    complete or an older event omitted them. ``result_omitted`` distinguishes a
    private or unavailable result from a tool that actually returned ``None``.
    Inference results are private unless the owning Agent explicitly enables
    ``expose_tool_results``. When exposed, results reflect the tool's return
    before hooks or context limits transform model history. A rejected action
    may never have started.

    IDs retain the executing child's identity; ``parent_action_id`` and
    ``delegation_id`` connect it to its coordinator. Timestamps are ISO strings,
    and ``duration_seconds`` is unknown when no start timestamp was observed.
    This is a view of run events, not another execution log.
    """

    tool_name: str
    arguments: dict[str, Any] | None
    result: Any
    outcome: _Outcome
    run_id: str | None
    task_id: str | None
    agent_name: str | None
    action_id: str | None
    parent_action_id: str | None
    delegation_id: str | None
    started_at: str | None
    finished_at: str
    duration_seconds: float | None
    result_omitted: bool = False
    error: dict[str, Any] | None = None
    reconciled: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a detached, JSON-compatible representation of this evidence."""
        return asdict(self)


def collect_tool_evidence(events: Iterable[RunEvent | dict[str, Any]]) -> tuple[ToolEvidence, ...]:
    """Collect one terminal observation per tool action from existing events.

    The first terminal receipt wins, including when delegation forwards both a
    live event and a final task snapshot. A verified reconciliation supersedes
    the failed receipt while retaining the original failure in the events.
    Agent-call envelopes are excluded. Actual child tool actions remain
    included with their correlation IDs.
    """
    collector = _ToolEvidenceCollector()
    results: dict[tuple[str | None, str], ToolEvidence] = {}
    for event in events:
        if not isinstance(event, RunEvent):
            event = RunEvent.from_dict(event)
        evidence = collector.add(event)
        if evidence is not None:
            key = (evidence.run_id, evidence.action_id or event.event_id)
            if evidence.reconciled:
                results.pop(key, None)  # Keep the order of the verified completions.
            results[key] = evidence
    return tuple(results.values())


class _ToolEvidenceCollector:
    """Incrementally derive the same view used by completed run reports."""

    def __init__(self, *, include_values: bool = True) -> None:
        # Citation resolution only needs identity and outcome. Avoid copying
        # potentially large or sensitive arguments and results in that view.
        self._include_values = include_values
        self._actions: dict[tuple[str | None, str], dict[str, Any]] = {}
        self._finished: dict[tuple[str | None, str], _Outcome] = {}

    def add(self, event: RunEvent) -> ToolEvidence | None:
        """Consume an event and return newly completed evidence, if any."""
        if not event.type.startswith("action."):
            return None
        payload = event.payload
        if str(payload.get("llm_event_type", "")).startswith("agent_call_"):
            return None
        metadata = payload.get("metadata")
        data = {**(metadata if isinstance(metadata, dict) else {}), **payload}
        action = data.get("action")
        action = action if isinstance(action, dict) else {}
        if action.get("kind") == "agent.call":
            return None
        if action.get("kind") and action["kind"] != "tool.call" and not payload.get("tool"):
            return None
        action_id = event.action_id or action.get("action_id") or data.get("action_id")
        key = (event.run_id, str(action_id or event.event_id))
        reconciled = event.type == "action.completed" and data.get("reconciled") is True
        if key in self._finished and not (reconciled and self._finished[key] == "failed"):
            return None
        state = self._actions.setdefault(key, {})
        if action.get("kind") == "tool.call" or payload.get("tool"):
            state["tool_name"] = action.get("name")
            body = action.get("payload")
            arguments = body.get("arguments") if isinstance(body, dict) else None
            if self._include_values and isinstance(arguments, dict):
                state["arguments"] = deepcopy(arguments)
        if data.get("tool"):
            state["tool_name"] = str(data["tool"])
        arguments = data.get("args")
        # Validation failures retain their rejection details, not unvalidated
        # model input presented as if it had passed the tool's schema.
        if self._include_values and isinstance(arguments, dict) and data.get("phase") != "validation":
            state["arguments"] = deepcopy(arguments)
        if event.type == "action.started":
            state.setdefault("started_at", event.timestamp)
        outcome = _TERMINAL_OUTCOMES.get(event.type)
        if outcome is None or not state.get("tool_name"):
            return None
        self._finished[key] = outcome
        self._actions.pop(key, None)
        error = data.get("error") or data.get("rejection")
        if not isinstance(error, dict):
            error = data.get("decision") if event.type == "action.denied" else None
        if not isinstance(error, dict) and data.get("message"):
            error = {"message": str(data["message"])}
        started_at = state.get("started_at")
        return ToolEvidence(
            tool_name=str(state["tool_name"]),
            arguments=state.get("arguments"),
            result=deepcopy(data.get("result")) if self._include_values else None,
            outcome=outcome,
            run_id=event.run_id,
            task_id=event.task_id,
            agent_name=event.agent_name,
            action_id=str(action_id) if action_id is not None else None,
            parent_action_id=event.parent_action_id,
            delegation_id=event.delegation_id,
            started_at=started_at,
            finished_at=event.timestamp,
            duration_seconds=_duration(started_at, event.timestamp),
            result_omitted=not self._include_values or bool(data.get("result_omitted")) or "result" not in data,
            error=deepcopy(error) if self._include_values and isinstance(error, dict) else None,
            reconciled=reconciled,
        )


def _duration(started_at: str | None, finished_at: str) -> float | None:
    if started_at is None:
        return None
    try:
        return max(0.0, (datetime.fromisoformat(finished_at) - datetime.fromisoformat(started_at)).total_seconds())
    except (TypeError, ValueError):
        return None
