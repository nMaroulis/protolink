"""Versioned work assignments for agents that share a memory scope."""

from __future__ import annotations

import builtins
from typing import Annotated, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from protolink.core.shared_memory import MemoryConflict, MemoryEntry, SharedMemory
from protolink.utils.id_generator import IDGenerator

BoardTaskStatus = Literal["open", "assigned", "claimed", "blocked", "failed", "completed"]
_Identifier = Annotated[str, Field(pattern=r"^\S(?:.*\S)?$")]
_Text = Annotated[str, Field(pattern=r"\S")]


class BoardTask(BaseModel):
    """Detached snapshot of one assignment, including its current version.

    An open task is available to anyone. Assigned work is reserved for its
    named agent, who claims it before reporting a result or a problem. The
    creator may reassign unfinished work. Completion is final.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)

    id: _Identifier
    prompt: _Text
    creator: _Identifier
    assignee: _Identifier | None
    status: BoardTaskStatus
    version: int = Field(ge=1)
    result: JsonValue = None
    reason: _Text | None = None

    @model_validator(mode="after")
    def _check_status(self) -> BoardTask:
        if (self.status == "open") != (self.assignee is None):
            raise ValueError("Only open tasks may be unassigned")
        if (self.status in ("blocked", "failed")) != (self.reason is not None):
            raise ValueError("A reason is required only for blocked or failed tasks")
        if self.status != "completed" and self.result is not None:
            raise ValueError("Only completed tasks may have a result")
        return self

    def to_dict(self) -> dict[str, Any]:
        """Return the assignment and its version in JSON-compatible form."""
        return self.model_dump(mode="json")


def _snapshot(entry: MemoryEntry) -> BoardTask:
    if not isinstance(entry.value, dict):
        raise ValueError(f"Invalid board task {entry.key!r}")
    return BoardTask.model_validate({**entry.value, "id": entry.key, "version": entry.version})


class TaskBoard:
    """Coordinate work with atomic claims and explicit owner changes.

    Supply a shared memory scope to persist assignments or share them with
    other workers. The board keeps its records under a separate "tasks"
    scope. The caller supplies trusted agent identities. A change to the
    board never starts or cancels an executing agent.

    Pass the version returned by claim as expected_version on completion,
    failure or blocking to reject delayed updates even if work is reassigned
    to the same worker. Every transition also checks the version it read
    before saving. Concurrent updates raise MemoryConflict, invalid changes
    raise ValueError, and mutations of missing tasks raise KeyError.

    >>> board = TaskBoard()
    >>> job = board.create("Check retry counts", creator="lead", assignee="billing")
    >>> claim = board.claim(job.id, "billing")
    >>> board.complete(job.id, "billing", {"retries": 23}, expected_version=claim.version).status
    'completed'
    """

    def __init__(self, memory: SharedMemory | None = None) -> None:
        """Use a private in-memory board by default."""
        if memory is not None and not isinstance(memory, SharedMemory):
            raise TypeError("memory must be a SharedMemory instance")
        self._tasks = (memory if memory is not None else SharedMemory()).scope("tasks")

    def _save(self, task: BoardTask, actor: str) -> BoardTask:
        entry = self._tasks.publish(
            task.id,
            task.model_dump(mode="json", exclude={"id", "version"}),
            author=actor,
            expected_version=task.version - 1,
        )
        return _snapshot(entry)

    def create(
        self, prompt: str, *, creator: str, assignee: str | None = None, task_id: str | None = None
    ) -> BoardTask:
        """Post open or reserved work. Reusing an existing ID raises MemoryConflict."""
        task = BoardTask(
            id=IDGenerator.generate_task_id() if task_id is None else task_id,
            prompt=prompt,
            creator=creator,
            assignee=assignee,
            status="open" if assignee is None else "assigned",
            version=1,
        )
        return self._save(task, creator)

    def get(self, task_id: str) -> BoardTask | None:
        """Read the latest snapshot or return None for an unknown ID."""
        entry = self._tasks.read(task_id)
        return _snapshot(entry) if entry is not None else None

    def history(self, task_id: str) -> builtins.list[BoardTask]:
        """Return the retained snapshots, oldest first, according to the memory's retention policy."""
        return [_snapshot(entry) for entry in self._tasks.history(task_id)]

    def list(self, *, status: BoardTaskStatus | None = None, assignee: str | None = None) -> builtins.list[BoardTask]:
        """List current snapshots matching all supplied filters."""
        if status is not None and status not in get_args(BoardTaskStatus):
            raise ValueError(f"Unknown board task status {status!r}")
        return [
            task
            for task in map(_snapshot, self._tasks.list())
            if (status is None or task.status == status) and (assignee is None or task.assignee == assignee)
        ]

    def _current(self, task_id: str, expected_version: int | None) -> BoardTask:
        task = self.get(task_id)
        if task is None:
            raise KeyError(task_id)
        if expected_version is not None:
            if type(expected_version) is not int or expected_version < 1:
                raise ValueError("expected_version must be a positive integer")
            if task.version != expected_version:
                raise MemoryConflict(task_id, expected_version, task.version)
        return task

    def _transition(
        self,
        task: BoardTask,
        status: BoardTaskStatus,
        assignee: str,
        *,
        actor: str,
        result: JsonValue = None,
        reason: str | None = None,
    ) -> BoardTask:
        """Preserve the original request and replace the outcome under one version check."""
        return self._save(
            BoardTask(
                id=task.id,
                prompt=task.prompt,
                creator=task.creator,
                assignee=assignee,
                status=status,
                version=task.version + 1,
                result=result,
                reason=reason,
            ),
            actor,
        )

    def assign(self, task_id: str, assignee: str, *, actor: str, expected_version: int | None = None) -> BoardTask:
        """Let the creator assign or reassign unfinished work, clearing any previous claim or problem."""
        task = self._current(task_id, expected_version)
        if actor != task.creator:
            raise ValueError("Only the task creator can assign work")
        if task.status == "completed":
            raise ValueError("Completed tasks cannot be reassigned")
        return self._transition(task, "assigned", assignee, actor=actor)

    def claim(self, task_id: str, agent: str, *, expected_version: int | None = None) -> BoardTask:
        """Reserve an open task or accept an assignment. Exactly one claim can succeed."""
        task = self._current(task_id, expected_version)
        if task.status not in ("open", "assigned") or task.assignee not in (None, agent):
            raise ValueError(f"Task {task_id!r} is unavailable to {agent!r}")
        return self._transition(task, "claimed", agent, actor=agent)

    def _report(
        self,
        task_id: str,
        agent: str,
        status: BoardTaskStatus,
        expected_version: int | None,
        *,
        result: JsonValue = None,
        reason: str | None = None,
    ) -> BoardTask:
        task = self._current(task_id, expected_version)
        if task.status != "claimed" or task.assignee != agent:
            raise ValueError("Only the agent holding the claim can report an outcome")
        return self._transition(task, status, agent, actor=agent, result=result, reason=reason)

    def complete(
        self, task_id: str, agent: str, result: JsonValue, *, expected_version: int | None = None
    ) -> BoardTask:
        """Close claimed work with a JSON-compatible result."""
        return self._report(task_id, agent, "completed", expected_version, result=result)

    def fail(self, task_id: str, agent: str, reason: str, *, expected_version: int | None = None) -> BoardTask:
        """Record a failed attempt. Retry requires an explicit new assignment."""
        return self._report(task_id, agent, "failed", expected_version, reason=reason)

    def block(self, task_id: str, agent: str, reason: str, *, expected_version: int | None = None) -> BoardTask:
        """Record a missing prerequisite and return control to the creator."""
        return self._report(task_id, agent, "blocked", expected_version, reason=reason)
