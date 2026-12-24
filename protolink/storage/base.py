"""Common storage interface for Protolink persistence adapters."""

from abc import ABC, abstractmethod
from collections.abc import Callable
from copy import copy
from typing import Any, Self
from urllib.parse import quote


class Storage(ABC):
    """Abstract base class for storage implementations.

    This class defines the interface for persistent storage mechanisms used by agents.
    It supports basic CRUD operations: save, load, update and delete.
    Implementations should handle the underlying storage details (e.g., file system, database).
    """

    @abstractmethod
    def save(self, data: Any) -> None:
        """Saves data to the storage.

        Args:
            data: The data to be saved. Structure depends on implementation.
        """
        pass

    @abstractmethod
    def load(self) -> Any:
        """Loads data from the storage.

        Returns:
            The loaded data, or None if empty/not found.
        """
        pass

    @abstractmethod
    def update(self, data: Any) -> None:
        """Updates existing data in the storage.

        Args:
            data: The new data to update.
        """
        pass

    @abstractmethod
    def delete(self) -> None:
        """Deletes the data from the storage."""
        pass


class AtomicStorage(Storage):
    """Optional storage interface for concurrent updates to named namespaces.

    Implementations bind operations to ``namespace`` and share the backing store
    with shallow copies. Override ``scope`` if your adapter requires a new handle.
    """

    namespace: str

    def scope(self, name: str) -> Self:
        """Return a child view on the same backend without modifying this one.

        Each name is one escaped path component, including any slashes and
        percent signs. Reserve the parent namespace and its descendants for the
        same application. Deleting a namespace leaves its children untouched.
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Scope name must be a nonblank string")
        child = copy(self)
        child.namespace = f"{self.namespace}/{quote(name, safe='')}"
        return child

    @abstractmethod
    def atomic_update(self, transform: Callable[[Any], Any]) -> Any:
        """Transform and replace a namespace atomically, returning the new value.

        The callback receives a detached snapshot, or None for a missing
        namespace. If it raises, the value remains unchanged. Keep it short
        and synchronous and avoid re-entering the storage from the callback.
        """
