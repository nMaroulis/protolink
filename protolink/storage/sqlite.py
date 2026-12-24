"""SQLite-backed key-value storage adapter for agent state."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from typing import Any

from protolink.storage.base import AtomicStorage


class SQLiteStorage(AtomicStorage):
    """SQLite-based storage implementation.

    Stores data as JSON in a SQLite database. Each instance is bound to a specific
    'namespace' (key) which acts as the primary identifier for the data.
    """

    def __init__(
        self,
        db_path: str = "storage.db",
        table_name: str = "storage",
        namespace: str = "default",
    ):
        """Initializes the SQLite storage.

        Args:
            db_path: Path to the SQLite database file.
            table_name: Name of the table to store data in.
            namespace: Unique identifier for this storage instance's data.
        """
        # Validate table name for injection attacks
        if not table_name.isidentifier():
            raise ValueError(f"Invalid table name: {table_name!r}")

        self.db_path = db_path
        self.table_name = table_name
        self.namespace = namespace
        self._init_db()

    def _init_db(self) -> None:
        """Initializes the database schema."""
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self.table_name} (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """
            )
            conn.commit()

    def _write(self, conn: sqlite3.Connection, data: Any) -> None:
        conn.execute(
            f"INSERT OR REPLACE INTO {self.table_name} (key, value) VALUES (?, ?)",
            (self.namespace, json.dumps(data)),
        )

    def _read(self, conn: sqlite3.Connection) -> Any:
        row = conn.execute(f"SELECT value FROM {self.table_name} WHERE key = ?", (self.namespace,)).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, data: Any) -> None:
        """Store the namespace value as JSON."""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            self._write(conn, data)

    def load(self) -> Any:
        """Loads data from the storage.

        Returns:
            The loaded data deserialized from JSON, or None if not found.
        """
        with closing(sqlite3.connect(self.db_path)) as conn:
            return self._read(conn)

    def atomic_update(self, transform: Callable[[Any], Any]) -> Any:
        """Reserve the writer before reading, rolling back if the update fails.

        The transaction covers other connections to this database, including
        other processes. Keep the synchronous callback short. The returned
        snapshot reflects JSON coercions, just like a subsequent load.
        """
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = transform(self._read(conn))
            self._write(conn, updated)
            return self._read(conn)

    def update(self, data: Any) -> None:
        """Updates existing data in the storage.

        Functionally equivalent to save() for this dictionary-style storage.
        """
        self.save(data)

    def delete(self) -> None:
        """Deletes the data from the storage."""
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(f"DELETE FROM {self.table_name} WHERE key = ?", (self.namespace,))
            conn.commit()
