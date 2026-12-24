"""Small, versioned JSON findings shared by cooperating agents and applications."""

from __future__ import annotations

import builtins
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue

from protolink.storage import AtomicStorage, InMemoryStorage
from protolink.utils import utc_now


class MemoryConflict(ValueError):  # noqa: N818
    """A conditional publish failed without changing the existing finding."""

    def __init__(self, key: str, expected_version: int, actual_version: int) -> None:
        """Expose both versions so the caller can reload and reconcile."""
        self.key = key
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(f"Memory conflict for {key!r}. Expected version {expected_version}, found {actual_version}")


def _identifier(name: str) -> str:
    if not isinstance(name, str) or not name or name.strip() != name:
        raise ValueError("Memory keys and authors must be nonblank strings without surrounding whitespace")
    return name


_Identifier = Annotated[str, AfterValidator(_identifier)]


class MemoryEntry(BaseModel):
    """Detached snapshot of one publication, with its author and UTC timestamp.

    Versions start at one and increase independently for each key in a scope.
    Changing a nested JSON value on this snapshot leaves storage untouched.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)

    key: _Identifier
    value: JsonValue
    author: _Identifier
    version: int = Field(ge=1)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        """Return a detached JSON-compatible record."""
        return self.model_dump(mode="json")


class SharedMemory:
    """Share JSON findings across workers with optional conditional writes.

    A new instance uses private in-memory storage. Pass the same AtomicStorage
    namespace to several instances for shared state, or use SQLiteStorage to
    persist across restarts. Memory uses a child namespace, leaving the
    storage's own value untouched. Use scope() to partition independent jobs.

    Each update reads and writes one scope as a unit. Keep entries small and
    store references to larger artifacts. The caller supplies trusted author
    names. Scope names select data and do not enforce permissions.

    >>> findings = SharedMemory().scope("incident-42")
    >>> finding = findings.publish("retries", 16, author="billing", expected_version=0)
    >>> findings.publish("retries", 19, author="billing", expected_version=finding.version).version
    2
    >>> [entry.value for entry in findings.history("retries")]
    [16, 19]
    """

    def __init__(
        self,
        storage: AtomicStorage | None = None,
        *,
        conflict_resolution: Literal["versioned", "overwrite"] = "versioned",
    ) -> None:
        """Keep all versions by default or retain only the latest with "overwrite".

        Both modes advance the version and enforce expected_version atomically.
        """
        if storage is not None and not isinstance(storage, AtomicStorage):
            raise TypeError("SharedMemory requires an AtomicStorage adapter")
        if conflict_resolution not in ("versioned", "overwrite"):
            raise ValueError("conflict_resolution must be 'versioned' or 'overwrite'")
        self._storage = storage if storage is not None else InMemoryStorage(store={}, ttl_heap=[])
        self._records = self._storage.scope("memory")
        self.conflict_resolution = conflict_resolution

    def scope(self, name: str) -> SharedMemory:
        """Return a child view with independent keys, versions and history."""
        return SharedMemory(self._storage.scope(name), conflict_resolution=self.conflict_resolution)

    def publish(
        self,
        key: str,
        value: JsonValue,
        *,
        author: str,
        expected_version: int | None = None,
        metadata: dict[str, JsonValue] | None = None,
    ) -> MemoryEntry:
        """Record a finding and return its committed snapshot.

        Omit expected_version to accept any previous version, pass zero to
        create a new key, or pass the version you read to prevent a lost
        update. A mismatch raises MemoryConflict before any write.
        """
        _identifier(key)
        if expected_version is not None and (type(expected_version) is not int or expected_version < 0):
            raise ValueError("expected_version must be a nonnegative integer")

        def append(records: Any) -> dict[str, Any]:
            if records is None:
                records = {}
            previous = records.get(key, [])
            version = MemoryEntry.model_validate(previous[-1]).version if previous else 0
            if expected_version is not None and expected_version != version:
                raise MemoryConflict(key, expected_version, version)
            entry = MemoryEntry(
                key=key,
                value=value,
                author=author,
                version=version + 1,
                metadata={} if metadata is None else metadata,
            )
            history = previous if self.conflict_resolution == "versioned" else []
            history.append(entry.to_dict())
            records[key] = history
            return records

        updated = self._records.atomic_update(append)
        return MemoryEntry.model_validate(updated[key][-1])

    def read(self, key: str) -> MemoryEntry | None:
        """Return the latest version or None when this key has never been published."""
        records = self._records.load() or {}
        history = records.get(_identifier(key))
        return MemoryEntry.model_validate(history[-1]) if history else None

    def history(self, key: str) -> builtins.list[MemoryEntry]:
        """Return retained versions in ascending order, or an empty list for a missing key."""
        records = self._records.load() or {}
        return [MemoryEntry.model_validate(record) for record in records.get(_identifier(key), [])]

    def list(self) -> builtins.list[MemoryEntry]:
        """Return one current version per key in order of first publication."""
        records = self._records.load() or {}
        return [MemoryEntry.model_validate(history[-1]) for history in records.values()]
