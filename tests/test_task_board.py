"""Work assignment ownership, version preconditions and persistence."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from protolink.core.shared_memory import MemoryConflict, SharedMemory
from protolink.core.task_board import BoardTask, TaskBoard
from protolink.storage import SQLiteStorage


def test_open_work_and_findings_have_separate_namespaces_and_detached_snapshots():
    memory = SharedMemory()
    finding = memory.publish("retries", 12, author="billing")
    board = TaskBoard(memory)
    job = board.create("Check retry counts", creator="lead", task_id="retries")
    assert job.status == "open" and job.assignee is None
    assert TaskBoard().get(job.id) is None
    assert TaskBoard(memory.scope("other")).list() == []
    assert memory.list() == [finding]

    worker = TaskBoard(memory)
    claim = worker.claim(job.id, "billing", expected_version=job.version)
    assert board.list(status="claimed", assignee="billing") == [claim]
    assert board.list(status="open") == board.list(assignee="support") == []
    result = {"evidence": [12]}
    completed = worker.complete(job.id, "billing", result, expected_version=claim.version)
    result["evidence"].append(42)
    assert completed.result == {"evidence": [12]}
    completed.result["evidence"].clear()
    recorded = board.get(job.id)
    assert recorded.result == {"evidence": [12]}
    assert BoardTask.model_validate(recorded.to_dict()) == recorded
    assert board.history(job.id) == [job, claim, recorded]
    assert [item.version for item in board.history(job.id)] == [1, 2, 3]
    assert [item.author for item in memory.scope("tasks").history(job.id)] == ["lead", "billing", "billing"]


def test_reserved_work_enforces_creator_and_claim_ownership_and_terminal_status():
    board = TaskBoard()
    job = board.create("Check renewals", creator="lead", assignee="billing")
    assert job.status == "assigned"
    with pytest.raises(MemoryConflict):
        board.create("Replace investigation", creator="support", task_id=job.id)
    with pytest.raises(ValueError, match="creator"):
        board.assign(job.id, "support", actor="billing")
    with pytest.raises(ValueError, match="unavailable"):
        board.claim(job.id, "support")
    with pytest.raises(ValueError, match="claim"):
        board.complete(job.id, "billing", None)
    claim = board.claim(job.id, "billing")
    with pytest.raises(ValueError, match="unavailable"):
        board.claim(job.id, "billing")
    for report in (board.complete, board.block, board.fail):
        with pytest.raises(ValueError, match="claim"):
            report(job.id, "support", "done")
    assert board.get(job.id) == claim
    completed = board.complete(job.id, "billing", result=False)
    assert completed.result is False
    with pytest.raises(ValueError, match="Completed"):
        board.assign(job.id, "support", actor="lead")
    with pytest.raises(ValueError, match="claim"):
        board.fail(job.id, "billing", "late failure")
    assert board.get(job.id) == completed


@pytest.mark.parametrize("outcome", ["blocked", "failed"])
def test_reassign_after_incomplete_attempt_preserves_history_on_disk(tmp_path, outcome):
    database = str(tmp_path / "report.db")
    board = TaskBoard(SharedMemory(storage=SQLiteStorage(database)))
    job = board.create("Investigate", creator="lead")
    assigned = board.assign(job.id, "support", actor="lead", expected_version=job.version)
    claim = board.claim(job.id, "support")
    report = board.block if outcome == "blocked" else board.fail
    problem = report(job.id, "support", "No records", expected_version=claim.version)
    assert problem.status == outcome and problem.reason == "No records"
    with pytest.raises(ValueError, match="unavailable"):
        board.claim(job.id, "support")

    restarted = TaskBoard(SharedMemory(storage=SQLiteStorage(database)))
    retry = restarted.assign(job.id, "billing", actor="lead", expected_version=problem.version)
    assert retry.status == "assigned" and retry.reason is None
    assert board.history(job.id) == [job, assigned, claim, problem, retry]
    board.claim(job.id, "billing")
    done = board.complete(job.id, "billing", 0)
    assert restarted.get(job.id) == done


def test_reclaim_by_same_agent_rejects_all_late_updates_even_when_assignee_matches():
    board = TaskBoard()
    job = board.create("Check renewals", creator="lead")
    first = board.claim(job.id, "billing")
    board.assign(job.id, "billing", actor="lead")
    current = board.claim(job.id, "billing")
    for report in (board.complete, board.block, board.fail):
        with pytest.raises(MemoryConflict):
            report(job.id, "billing", "stale", expected_version=first.version)
    with pytest.raises(MemoryConflict):
        board.assign(job.id, "support", actor="lead", expected_version=first.version)
    assert board.get(job.id) == current


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_exactly_one_claim_commits_even_when_all_workers_read_the_same_snapshot(tmp_path, backend):
    workers = 4
    readers = Barrier(workers, timeout=5)

    class ConcurrentBoard(TaskBoard):
        def get(self, task_id):
            snapshot = super().get(task_id)
            readers.wait()
            return snapshot

    database = str(tmp_path / "claims.db")
    memory = SharedMemory() if backend == "memory" else SharedMemory(storage=SQLiteStorage(database))
    board = TaskBoard(memory)
    job = board.create("Review", creator="lead")

    def claim(index):
        shared = memory if backend == "memory" else SharedMemory(storage=SQLiteStorage(database))
        try:
            return ConcurrentBoard(shared).claim(job.id, f"worker-{index}")
        except MemoryConflict:
            return None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        claims = [result for result in pool.map(claim, range(workers)) if result is not None]
    assert claims == [board.get(job.id)]
    assert claims[0].status == "claimed" and claims[0].version == 2
    assert board.history(job.id) == [job, claims[0]]


def test_invalid_requests_never_change_assignments():
    board = TaskBoard()
    with pytest.raises(ValueError):
        board.create(" ", creator="lead")
    with pytest.raises(ValueError):
        board.create("Review", creator="lead", assignee=" billing")
    assert board.get("missing") is None
    with pytest.raises(KeyError):
        board.claim("missing", "billing")
    with pytest.raises(ValueError, match="status"):
        board.list(status="finished")
    assert board.list() == []

    job = board.create("Review", creator="lead")
    for version in (0, -1, True, 1.0, "1"):
        with pytest.raises(ValueError, match="expected_version"):
            board.claim(job.id, "billing", expected_version=version)
    claim = board.claim(job.id, "billing")
    with pytest.raises(ValueError):
        board.block(job.id, "billing", "   ")
    for result in (object(), {"invalid": float("inf")}):
        with pytest.raises(ValueError):
            board.complete(job.id, "billing", result)
    assert board.history(job.id) == [job, claim]
