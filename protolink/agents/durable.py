"""Simple continuation APIs over server-owned execution checkpoints."""

from __future__ import annotations

from typing import Any

from protolink.agents._roster import local_agents
from protolink.core.durable import RunInterrupted, _json, configuration_fingerprint, resume_response
from protolink.core.run_context import RunContext
from protolink.core.task import Task, TaskState
from protolink.storage.durable import SCHEMA_VERSION, CheckpointMismatchError, DurableExecutionError

from ._typing import _AgentMixinBase

_UNSET = object()


class AgentDurableMixin(_AgentMixinBase):
    """Continue the default loop without replaying its committed side effects."""

    async def resume_task(
        self,
        run_id: str,
        *,
        request_id: str | None = None,
        approved: bool | None = None,
        answer: Any = _UNSET,
        fingerprint: str | None = None,
    ) -> Task:
        """Resume a checkpoint and return its complete Task.

        Supply the current request ID and either ``approved=True/False`` or
        ``answer=text/None``. Omitting a response retries a safe saved boundary
        or returns the same pending interruption. For a cooperative work handoff,
        calling this method without a response explicitly grants the next bounded
        slice; it never resets shared usage or correction history. Fingerprints may be supplied
        by an authenticated UI to reject stale previews. Run/request IDs are
        correlation values; the application authenticates and scopes access.
        """
        if self.durability is None:
            raise DurableExecutionError("Configure durability before resuming a run")
        checkpoint = self.durability.get(run_id)
        if checkpoint is None:
            raise DurableExecutionError(f"Unknown durable run '{run_id}'")
        if checkpoint.data.get("version") != SCHEMA_VERSION:
            raise CheckpointMismatchError("Unsupported execution checkpoint version")
        if checkpoint.agent_name != self.card.name or checkpoint.data["configuration"] != configuration_fingerprint(
            self
        ):
            raise CheckpointMismatchError("Checkpoint does not match this agent's execution contract")
        if checkpoint.status in {"failed", "canceled"}:
            raise DurableExecutionError(f"A {checkpoint.status} run cannot be resumed")
        response = None
        if approved is not None or answer is not _UNSET:
            pending = checkpoint.data.get("interruption")
            if pending is None:
                raise DurableExecutionError("Run has no pending approval or question")
            if request_id is None:
                raise ValueError("A response requires the pending request_id")
            response = {
                "request_id": request_id,
                "fingerprint": pending["fingerprint"] if fingerprint is None else fingerprint,
            }
            if approved is not None:
                if answer is not _UNSET:
                    raise ValueError("Supply approved or answer, not both")
                response["approved"] = approved
            else:
                response["answer"] = answer
        elif request_id is not None or fingerprint is not None:
            raise ValueError("request_id/fingerprint require an approval or input response")
        elif (pending := checkpoint.data.get("interruption")) is not None and pending["kind"] == "yield":
            response = {
                "request_id": pending["request_id"],
                "fingerprint": pending["fingerprint"],
                "continue": True,
            }
        task = Task.from_dict(checkpoint.data["task"])
        if checkpoint.status == "completed":
            if response is not None:
                raise DurableExecutionError("Run is already complete")
            return task
        # A recovered execution is an explicit new attempt of the saved cursor.
        # An uncertain Task may have been marked failed by its old live wrapper.
        if task.state is TaskState.FAILED:
            task.state = TaskState.WORKING
            task.metadata.pop("error", None)
        with resume_response(run_id, response):
            return await self.run_task(task)

    async def resume(
        self,
        run_id: str,
        *,
        request_id: str | None = None,
        approved: bool | None = None,
        answer: Any = _UNSET,
        fingerprint: str | None = None,
    ) -> Any:
        """Resume and return final output, matching invoke's convenience contract.

        Raises RunInterrupted for another durable wait; use resume_task to
        inspect the protocol state instead. Completed runs return stored output.
        With a pending work handoff, omitting a response explicitly authorizes
        one more bounded slice under the same cumulative budgets.
        """
        task = await self.resume_task(
            run_id, request_id=request_id, approved=approved, answer=answer, fingerprint=fingerprint
        )
        if task.state is TaskState.INPUT_REQUIRED and "interruption" in task.metadata:
            raise RunInterrupted(task)
        task.raise_for_status()
        return task.get_output()

    def reconcile(self, run_id: str, action_id: str, *, result: Any) -> None:
        """Record an externally verified outcome for an uncertain action.

        Trusted application code calls this after inspecting the external system.
        It executes nothing and never invents rollback. The JSON result becomes
        the committed receipt used by the original pending action on resume.
        Local child records may be reconciled through their configured parent.
        """
        if self.durability is None:
            raise DurableExecutionError("Configure durability before reconciling a run")
        checkpoint = self.durability.get(run_id)
        if checkpoint is None:
            raise DurableExecutionError("Unknown durable run")
        if checkpoint.data.get("version") != SCHEMA_VERSION:
            raise CheckpointMismatchError("Unsupported execution checkpoint version")
        candidates: list[Any] = [self]
        visited: set[int] = set()
        owner = None
        while candidates:
            candidate = candidates.pop()
            if id(candidate) in visited:
                continue
            visited.add(id(candidate))
            if candidate.card.name == checkpoint.agent_name and checkpoint.data[
                "configuration"
            ] == configuration_fingerprint(candidate):
                owner = candidate
                break
            candidates.extend(local_agents(candidate).values())
        if owner is None:
            raise CheckpointMismatchError("Checkpoint is outside this configured local agent tree")
        token, record = self.durability.acquire(run_id, checkpoint.agent_name, checkpoint.data)
        try:
            if record.data.get("version") != SCHEMA_VERSION or record.data.get(
                "configuration"
            ) != configuration_fingerprint(owner):
                raise CheckpointMismatchError("Execution contract changed before reconciliation")
            entry = next(
                (entry for entry in record.data["actions"].values() if entry["action"]["action_id"] == action_id), None
            )
            if entry is None or entry["state"] not in {"executing", "uncertain"}:
                raise DurableExecutionError("Action is not an unresolved execution")
            if child_task := entry.get("child_task"):
                # Replacing the delegation would bypass a pending child contract
                # or discard the receipt the application just verified.
                child_id = RunContext.from_task(Task.from_dict(child_task)).run_id
                child = self.durability.get(child_id)
                if child is not None and any(
                    item["state"] in {"executing", "uncertain"} or item.get("reconciled")
                    for item in child.data["actions"].values()
                ):
                    raise DurableExecutionError(
                        "Reconcile the child run ID and its unresolved action ID, then resume the root run"
                    )
            # Reconciliation supplies the final data. Never run a tool or its repair
            # callback to infer what an earlier, possibly committed action returned.
            tool = owner.tools.get(entry.get("tool_name"))
            if tool is not None and getattr(tool, "validate_output", False) is True:
                from protolink.tools.schema import validate_tool_output

                result = validate_tool_output(tool.name, result, tool.output_schema)
            entry.update(state="succeeded", result=_json(result), reconciled=True)
            self.durability.save(run_id, token, "ready", record.data)
        finally:
            self.durability.release(run_id, token)
