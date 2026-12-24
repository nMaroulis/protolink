"""Small working sets, optimistic concurrency and atomic storage adapters."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest

from protolink.core.shared_memory import MemoryConflict, MemoryEntry, SharedMemory
from protolink.storage import InMemoryStorage, SQLiteStorage


@pytest.fixture(params=["memory", "sqlite"])
def stores(request, tmp_path):
    """Return two independent handles to the same backing store."""
    if request.param == "memory":
        data = {}
        return InMemoryStorage(store=data), InMemoryStorage(store=data)
    path = str(tmp_path / "memory.db")
    return SQLiteStorage(path), SQLiteStorage(path)


def test_atomic_update_detaches_values_and_rolls_back_exceptions(stores):
    first, second = stores
    value = first.atomic_update(lambda existing: {"count": [existing, 1]})
    value["count"].append(2)
    assert second.load() == {"count": [None, 1]}

    def broken(existing):
        existing["count"].append(3)
        raise ValueError("aborted")

    with pytest.raises(ValueError, match="aborted"):
        second.atomic_update(broken)
    assert first.load() == {"count": [None, 1]}
    assert first.atomic_update(lambda existing: existing["count"][-1] + 1) == 2
    assert second.load() == 2


def test_sqlite_atomic_update_returns_the_committed_json_snapshot(tmp_path):
    storage = SQLiteStorage(str(tmp_path / "memory.db"))
    committed = storage.atomic_update(lambda _: {1: ("orders", 3)})
    assert committed == storage.load() == {"1": ["orders", 3]}


def test_failed_conditional_publication_does_not_refresh_memory_ttl(monkeypatch):
    clock = Mock()
    monkeypatch.setattr("protolink.storage.memory.time", clock)
    clock.time.return_value = 0
    store = InMemoryStorage(ttl=10, store={}, ttl_heap=[])
    memory = SharedMemory(store)
    memory.publish("active", 1, author="lead")
    clock.time.return_value = 9
    with pytest.raises(MemoryConflict):
        memory.publish("active", 2, author="other", expected_version=0)
    clock.time.return_value = 11
    assert store.cleanup_expired() == 1
    assert memory.read("active") is None


def test_scopes_isolate_nested_names_and_preserve_existing_storage(stores):
    first, second = stores
    first.save({"existing": "application data"})
    root = SharedMemory(first)
    child = root.scope("customer/1")
    entry = child.publish("retries", 0, author="billing")
    assert SharedMemory(second).scope("customer/1").read("retries") == entry
    assert root.list() == root.scope("customer").scope("1").list() == root.scope("customer%2F1").list() == []
    assert root.scope("customer/2").history("retries") == []
    assert second.load() == {"existing": "application data"}
    with pytest.raises(ValueError):
        root.scope(" ")


def test_default_instances_are_private_and_return_detached_snapshots():
    memory = SharedMemory()
    finding, evidence = {"counts": [2]}, {"source": ["orders"]}
    entry = memory.publish("active", finding, author="product", metadata=evidence)
    assert SharedMemory().read("active") is None
    finding["counts"].append(3)
    evidence["source"].clear()
    assert entry.value == {"counts": [2]} and entry.metadata == {"source": ["orders"]}
    assert MemoryEntry.model_validate(entry.to_dict()) == entry
    for snapshot in (entry, memory.read("active"), memory.history("active")[0], memory.list()[0]):
        snapshot.value["counts"].append(4)
        snapshot.metadata["source"].clear()
    stored = memory.read("active")
    assert stored.value == {"counts": [2]} and stored.metadata == {"source": ["orders"]}


def test_conditional_writes_preserve_history_and_report_failed_preconditions(stores):
    memory, other = (SharedMemory(store) for store in stores)
    with pytest.raises(MemoryConflict) as missing:
        memory.publish("a", None, author="billing", expected_version=1)
    assert missing.value.actual_version == 0
    first = memory.publish("a", None, author="billing", expected_version=0)
    second = memory.publish("b", value=False, author="support")
    updated = other.publish("a", {"count": 7}, author="lead", expected_version=first.version)
    for expected in [0, first.version]:
        with pytest.raises(MemoryConflict) as conflict:
            memory.publish("a", 3, author="stale", expected_version=expected)
        assert conflict.value.key == "a"
        assert conflict.value.expected_version == expected
        assert conflict.value.actual_version == 2
    assert memory.list() == [updated, second]
    assert other.history("a") == [first, updated]
    assert first.version == second.version == 1


def test_overwrite_keeps_monotonic_versions_and_checks_for_conflicts():
    memory = SharedMemory(conflict_resolution="overwrite").scope("discussion")
    initial = memory.publish("next", "review", author="lead")
    update = memory.publish("next", "verify", author="lead")
    with pytest.raises(MemoryConflict):
        memory.publish("next", "review", author="reviewer", expected_version=initial.version)
    assert update.version == 2
    assert memory.history("next") == [update]


def test_simultaneous_updates_keep_every_version(stores):
    workers = 6
    ready = Barrier(workers, timeout=5)

    def publish(index):
        memory = SharedMemory(stores[index % 2])
        ready.wait()
        return memory.publish("evidence", index, author=f"analyst-{index}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        entries = list(pool.map(publish, range(workers)))
    history = SharedMemory(stores[0]).history("evidence")
    assert history == sorted(entries, key=lambda entry: entry.version)
    assert [entry.version for entry in history] == list(range(1, workers + 1))


def test_invalid_publications_preserve_the_last_valid_version(stores):
    memory = SharedMemory(stores[0])
    entry = memory.publish("a", 1, author="billing")
    for args in [
        {"key": " "},
        {"author": " reviewer"},
        {"value": object()},
        {"value": {"bad": float("inf")}},
        {"metadata": {"bad": float("nan")}},
        {"expected_version": True},
        {"expected_version": -1},
        {"expected_version": 1.0},
    ]:
        with pytest.raises(ValueError):
            memory.publish(**({"key": "a", "value": 2, "author": "other"} | args))
    assert memory.history("a") == memory.list() == [entry]
    with pytest.raises(TypeError, match="AtomicStorage"):
        SharedMemory(object())
    with pytest.raises(ValueError, match="conflict_resolution"):
        SharedMemory(conflict_resolution="unsafe")


def test_cleanup_respects_each_namespaces_own_expiry(monkeypatch):
    clock = Mock()
    monkeypatch.setattr("protolink.storage.memory.time", clock)
    store, heap = {}, []
    short = InMemoryStorage("short", ttl=2, store=store, ttl_heap=heap)
    long = InMemoryStorage("long", ttl=10, store=store, ttl_heap=heap)
    memory = SharedMemory(long)
    clock.time.return_value = 0
    short.save("cache")
    memory.publish("active", 1, author="lead")
    clock.time.return_value = 3
    assert long.cleanup_expired() == 1
    clock.time.return_value = 9
    memory.publish("active", 2, author="lead")
    clock.time.return_value = 12
    assert short.cleanup_expired() == 0
    assert memory.read("active").version == 2
    clock.time.return_value = 23
    assert short.cleanup_expired() == 1
    assert memory.read("active") is None


def test_private_storage_expiry_cannot_prune_another_store(monkeypatch):
    clock = Mock()
    monkeypatch.setattr("protolink.storage.memory.time", clock)
    clock.time.return_value = 0
    first = InMemoryStorage("shared-name", ttl=5, store={})
    second = InMemoryStorage("shared-name", ttl=10, store={})
    first.save("first")
    second.save("second")
    clock.time.return_value = 6
    assert second.cleanup_expired() == 0
    assert first.cleanup_expired() == 1
    assert second.load() == "second"
