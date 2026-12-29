"""Resolve explicit answer citations against completed actions in one run report."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any

from protolink.core.evidence import _ToolEvidenceCollector

if TYPE_CHECKING:
    from protolink.core.report import RunReport

_MARKER = re.compile(r"\[cite:([^\[\]\n]*)(\]?)")
_BOUNDARY = re.compile(r"(?<=[.!?])\s+|\n+")


def _source_metadata(tool: Any, result: Any) -> dict[str, Any]:
    """Capture source identities before context offloading or history hooks."""
    if not isinstance(result, dict):
        return {}
    if getattr(tool, "_protolink_ephemeral_result", False) and isinstance(result.get("hits"), list):
        from protolink.rag.models import stable_id

        return {
            "retrieval_sources": [
                stable_id("source", hit["source"])
                if isinstance(hit, dict) and isinstance(hit.get("source"), str) and hit["source"]
                else None
                for hit in result["hits"]
            ]
        }
    if getattr(tool, "_protolink_swarm_publish", False):
        key, version = result.get("key"), result.get("version")
        if isinstance(key, str) and type(version) is int:
            return {"publication": {"key": key, "version": version}}
    return {}


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """One observed source. References contain no tool inputs, return values or passages."""

    label: str
    agent_name: str
    action_id: str
    run_id: str | None
    task_id: str | None
    tool_name: str | None = None
    artifact_id: str | None = None
    parent_action_id: str | None = None
    delegation_id: str | None = None
    source_id: str | None = None
    rank: int | None = None
    memory_key: str | None = None
    memory_version: int | None = None
    reconciled: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a detached, JSON-compatible reference."""
        return asdict(self)


@dataclass(frozen=True, slots=True, kw_only=True)
class RunCitation(EvidenceRef):
    """An explicit link in the final text. Resolution does not prove the claim."""

    claim: str
    marker: str


def collect_evidence(report: RunReport) -> tuple[EvidenceRef, ...]:
    """Index actual tool receipts and completed consultations, including forwarded child events."""
    items = (report.final_task or {}).get("artifacts")
    artifacts: dict[str, set[str]] = defaultdict(set)
    artifact_counts: Counter[str] = Counter()
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        action_id, artifact_id = item.get("action_id"), item.get("id")
        if not isinstance(artifact_id, str) or not artifact_id:
            continue
        artifact_counts[artifact_id] += 1
        if isinstance(action_id, str) and item.get("kind") in ("action_result", "result"):
            artifacts[action_id].add(artifact_id)
    collector = _ToolEvidenceCollector(include_values=False)
    completions: dict[tuple[str | None, str], tuple[str, str]] = {}
    ambiguous = set()
    sources = []
    for event in report.events:
        receipt = collector.add(event)
        if event.type != "action.completed":
            continue
        payload = event.payload
        data = payload.get("metadata", payload)
        if not isinstance(data, dict):
            data = payload
        action = payload.get("action")
        action_id = receipt.action_id if receipt is not None else event.action_id or data.get("action_id")
        if not action_id and isinstance(action, dict):
            action_id = action.get("action_id")
        if not isinstance(action_id, str) or not action_id:
            continue
        # Redaction may collapse different actions onto one ID. A forwarded
        # copy retains its original event ID and timestamp when normalized again.
        key = (event.run_id, action_id)
        completion = (str(payload.get("event_id") or event.event_id), event.timestamp)
        if key in completions:
            if completions[key] != completion:
                ambiguous.add(key)
            continue
        if receipt is not None and receipt.agent_name:
            agent, tool = receipt.agent_name, receipt.tool_name
            name = f"{agent}.{tool}"
        else:
            # Explicit worker facades emit the authorized agent.call directly.
            # Model-selected consultations use the LLM event envelope.
            if isinstance(action, dict) and action.get("kind") == "agent.call":
                request = action.get("payload")
                if not isinstance(request, dict) or request.get("action") != "infer":
                    continue
                agent = action.get("name")
            elif payload.get("llm_event_type") == "agent_call_result" and data.get("action") == "infer":
                agent = data.get("agent")
            else:
                continue
            if not isinstance(agent, str) or not agent:
                continue
            tool = None
            name = f"agent:{agent}"
        completions[key] = completion
        source = EvidenceRef(
            label=name,
            agent_name=agent,
            tool_name=tool,
            action_id=action_id,
            run_id=event.run_id,
            task_id=event.task_id,
            parent_action_id=event.parent_action_id,
            delegation_id=event.delegation_id,
            reconciled=receipt.reconciled if receipt is not None else False,
        )
        publication = data.get("publication")
        if tool == "swarm_publish" and isinstance(publication, dict):
            version = publication.get("version")
            if type(version) is int and version > 0 and isinstance(publication.get("key"), str):
                source = replace(source, memory_key=publication["key"], memory_version=version)
        sources.append((source, data.get("retrieval_sources") if tool else None))

    # An unqualified name is safe only when there is one completed call.
    counts = Counter(source.label for source, _ in sources)
    action_counts = Counter(source.action_id for source, _ in sources)
    # A missing occurrence would shift all later numbered markers for that name.
    ambiguous_names = {source.label for source, _ in sources if (source.run_id, source.action_id) in ambiguous}
    positions = Counter()
    references = []
    for source, hits in sources:
        if source.label in ambiguous_names:
            continue
        # Artifacts carry an action ID but no run ID. Never guess when two
        # workers reused an ID or multiple results claim the same action.
        candidates = artifacts.get(source.action_id)
        if action_counts[source.action_id] == 1 and candidates and len(candidates) == 1:
            artifact_id = next(iter(candidates))
            if artifact_counts[artifact_id] == 1:
                source = replace(source, artifact_id=artifact_id)
        positions[source.label] += 1
        if counts[source.label] > 1:
            source = replace(source, label=f"{source.label}#{positions[source.label]}")
        references.append(source)
        if isinstance(hits, list):
            for rank, source_id in enumerate(hits, 1):
                if isinstance(source_id, str) and re.fullmatch(r"source_[0-9a-f]{24}", source_id):
                    references.append(replace(source, label=f"{source.label}/{rank}", rank=rank, source_id=source_id))
    return tuple(references)


def resolve_citations(report: RunReport) -> tuple[tuple[RunCitation, ...], tuple[str, ...]]:
    """Read only the recorded final answer. Never parse prompts, intermediate text or tool outputs."""
    from protolink.core.message import Message
    from protolink.core.task import Task

    final = report.final_task
    if not final or final.get("state") != "completed":
        return (), ()
    try:
        task = Task.from_dict(final)
        item = task.get_last_item()
        if isinstance(item, Message) and item.role not in {"agent", "assistant"}:
            return (), ()
        part = task.get_last_part()
        if part is None or part.type not in {"infer_output", "text"}:
            return (), ()
        # Use the same result boundary as Task callers. Previews and diagnostics
        # can carry text or inference parts without being an answer.
        answer = task.get_output()
    except (KeyError, TypeError, ValueError, AttributeError):
        # A redacted report may no longer contain a complete task.
        return (), ()
    if not isinstance(answer, str) or "[cite:" not in answer:
        return (), ()
    index = defaultdict(list)
    for ref in collect_evidence(report):
        index[ref.label].append(ref)
        if ref.rank is None:
            index[f"action:{ref.action_id}"].append(ref)
            if ref.artifact_id:
                index[f"artifact:{ref.artifact_id}"].append(ref)
            if ref.memory_key is not None:
                index[f"memory:{ref.memory_key}@{ref.memory_version}"].append(ref)

    citations, unresolved = [], []
    previous = 0
    claim = ""
    for match in _MARKER.finditer(answer):
        fragment = answer[previous : match.start()]
        if fragment.strip():
            claim = _BOUNDARY.split(fragment.strip())[-1].strip()
        elif "\n" in fragment:
            claim = ""
        previous = match.end()
        candidates = index.get(match[1], [])
        if not match[2] or len(candidates) != 1 or not any(char.isalnum() for char in claim):
            unresolved.append(match[0])
            continue
        citations.append(RunCitation(**candidates[0].to_dict(), claim=claim, marker=match[0]))
    return tuple(citations), tuple(unresolved)
