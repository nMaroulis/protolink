"""Private, per-inference tools over a swarm's shared session state."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from protolink.core.durable import current_durable_run
from protolink.core.run_context import RunContext
from protolink.core.shared_memory import MemoryConflict, SharedMemory
from protolink.core.task_board import TaskBoard
from protolink.tools import Tool, ToolRejectedError

if TYPE_CHECKING:
    from protolink.agents.subagents import SubagentSupervisor


@contextmanager
def _checked_write() -> Generator[None, None, None]:
    """Only conflicts known to precede a write can be corrected automatically."""
    try:
        yield
    except MemoryConflict as error:
        raise ToolRejectedError(
            str(error), code="stale_version", suggestion="Read the latest version before trying again."
        ) from error


@dataclass(frozen=True)
class Collaboration:
    """A member can write only as itself, and dispatch only to its own routes."""

    memory: SharedMemory
    member: str
    destinations: tuple[str, ...]
    tasks: bool
    session: str | None = None

    def tools(
        self,
        context: RunContext,
        supervisor: SubagentSupervisor | None,
        delegate: Callable[[str, str], Awaitable[Any]],
    ) -> list[Tool]:
        root = supervisor.root.context if supervisor else context
        scope = self.session or root.session_id or root.run_id
        durable = current_durable_run()
        if durable is not None:
            scope = durable.root.data.get("swarm_session", scope)
        memory = self.memory.scope(scope)
        actor = self.member

        def swarm_read(key: str | None = None, after_version: int = 0) -> Any:
            """List findings or read one key. Pass its last version as after_version to check for a newer value."""
            if key is None:
                return [item.to_dict() for item in memory.list() if item.version > after_version]
            entry = memory.read(key)
            return entry.to_dict() if entry and entry.version > after_version else None

        def swarm_publish(
            key: str, value: Any, evidence: list[str] | None = None, expected_version: int | None = None
        ) -> dict[str, Any]:
            """Share a finding, hypothesis or progress with optional evidence. Version zero creates a new key."""
            with _checked_write():
                entry = memory.publish(
                    key,
                    value,
                    author=actor,
                    metadata={"evidence": [*(evidence or [])]},
                    expected_version=expected_version,
                )
            if supervisor is not None:
                supervisor.root.discoveries.setdefault(entry.key, actor)
            return entry.to_dict()

        publish = Tool.from_callable(swarm_publish, capabilities=["swarm.memory.write"])
        publish._protolink_swarm_publish = True
        tools = [Tool.from_callable(swarm_read, capabilities=["swarm.memory.read"]), publish]
        if not self.tasks:
            return tools

        board = TaskBoard(memory)

        def destination(name: str) -> None:
            if name not in self.destinations:
                raise ToolRejectedError(
                    "Choose a reachable swarm worker.", code="unknown_agent", details={"allowed": self.destinations}
                )

        def swarm_tasks(task_id: str | None = None, after_version: int = 0) -> list[dict[str, Any]]:
            """List tasks or check a specific task for updates since its last known version."""
            items = board.list() if task_id is None else [board.get(task_id)]
            return [item.to_dict() for item in items if item is not None and item.version > after_version]

        def swarm_create_task(prompt: str, assignee: str | None = None) -> dict[str, Any]:
            """Post open work or assign a local peer. Call swarm_dispatch_task separately to start it."""
            if assignee is not None:
                destination(assignee)
            return board.create(prompt, creator=actor, assignee=assignee).to_dict()

        def swarm_assign_task(task_id: str, assignee: str, expected_version: int) -> dict[str, Any]:
            """Assign or reassign work you created. A reassignment invalidates previous claims."""
            destination(assignee)
            with _checked_write():
                return board.assign(task_id, assignee, actor=actor, expected_version=expected_version).to_dict()

        def swarm_claim_task(task_id: str, expected_version: int) -> dict[str, Any]:
            """Claim open work or accept a task assigned to you before doing it."""
            with _checked_write():
                return board.claim(task_id, actor, expected_version=expected_version).to_dict()

        def swarm_finish_task(
            task_id: str,
            expected_version: int,
            result: str,
            status: Literal["completed", "blocked", "failed"] = "completed",
        ) -> dict[str, Any]:
            """Finish work you claimed. For blocked or failed work, give the reason as the result."""
            report = {"completed": board.complete, "blocked": board.block, "failed": board.fail}[status]
            with _checked_write():
                return report(task_id, actor, result, expected_version=expected_version).to_dict()

        async def swarm_dispatch_task(task_id: str, expected_version: int) -> dict[str, Any]:
            """Run your assigned task on its named worker now and record its answer or failure."""
            job = board.get(task_id)
            if job is None or job.creator != actor or job.status != "assigned" or job.assignee is None:
                raise ToolRejectedError("Choose your own assigned, unclaimed task.", code="invalid_assignment")
            worker = job.assignee
            destination(worker)
            with _checked_write():
                if expected_version != job.version:
                    raise MemoryConflict(task_id, expected_version, job.version)
                claim = board.claim(task_id, worker, expected_version=job.version)
            try:
                result = await delegate(worker, claim.prompt)
                return board.complete(task_id, worker, result, expected_version=claim.version).to_dict()
            except (Exception, asyncio.CancelledError) as error:
                # A concurrent reassignment takes precedence over a delayed result.
                try:
                    board.fail(task_id, worker, type(error).__name__, expected_version=claim.version)
                except MemoryConflict:
                    pass
                except Exception as cleanup_error:
                    # Preserve cancellation and the original denial or failure.
                    error.add_note(f"Could not record task failure ({type(cleanup_error).__name__})")
                if isinstance(error, ToolRejectedError):
                    # A claim was committed, so this is not a no-change rejection.
                    raise RuntimeError("Delegation rejected after claiming the task") from error
                raise

        tools.append(Tool.from_callable(swarm_tasks, capabilities=["swarm.tasks.read"]))
        tools.append(Tool.from_callable(swarm_create_task, capabilities=["swarm.tasks.write"]))
        for function in (swarm_assign_task, swarm_claim_task, swarm_finish_task):
            tools.append(Tool.from_callable(function, capabilities=["swarm.tasks.read", "swarm.tasks.write"]))
        if self.destinations and supervisor is not None and durable is None:
            tools.append(
                Tool.from_callable(
                    swarm_dispatch_task, capabilities=["swarm.tasks.read", "swarm.tasks.write", "agent.delegate"]
                )
            )
        return tools
