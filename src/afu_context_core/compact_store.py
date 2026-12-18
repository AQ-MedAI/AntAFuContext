"""Persistence for completed asynchronous compact snapshots."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Protocol, runtime_checkable

from afu_context_core.exceptions import ContextStoreError
from afu_context_core.models import CompactSnapshot


@runtime_checkable
class CompactStore(Protocol):
    def put_snapshot(self, snapshot: CompactSnapshot) -> None: ...

    def get_latest_snapshot(self, session_id: str) -> CompactSnapshot | None: ...


@runtime_checkable
class AtomicCompactStore(CompactStore, Protocol):
    """Optional compare-and-set support for shared remote stores."""

    def compare_and_set_snapshot(
        self, snapshot: CompactSnapshot, expected_id: str | None
    ) -> bool: ...


class InMemoryCompactStore:
    def __init__(self) -> None:
        self._snapshots: dict[str, CompactSnapshot] = {}

    def put_snapshot(self, snapshot: CompactSnapshot) -> None:
        self._snapshots[snapshot.session_id] = snapshot.model_copy(deep=True)

    def get_latest_snapshot(self, session_id: str) -> CompactSnapshot | None:
        snapshot = self._snapshots.get(session_id)
        return snapshot.model_copy(deep=True) if snapshot is not None else None


class SQLiteCompactStore:
    """Append-only session snapshot store that may share the artifact DB file."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock, self._connection:
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS compact_snapshot (
                    snapshot_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    source_fingerprint TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_compact_snapshot_session "
                "ON compact_snapshot(session_id, created_at)"
            )

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> SQLiteCompactStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def put_snapshot(self, snapshot: CompactSnapshot) -> None:
        payload = snapshot.model_dump_json()
        with self._lock, self._connection:
            self._connection.execute(
                # Re-putting an existing snapshot (switching back to an earlier
                # branch) must make it the session's latest again.
                "INSERT INTO compact_snapshot("
                "snapshot_id, session_id, source_fingerprint, snapshot_json, created_at"
                ") VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(snapshot_id) DO UPDATE SET created_at = excluded.created_at",
                (
                    snapshot.id,
                    snapshot.session_id,
                    snapshot.source_fingerprint,
                    payload,
                    snapshot.created_at.isoformat(),
                ),
            )

    def get_latest_snapshot(self, session_id: str) -> CompactSnapshot | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT snapshot_json FROM compact_snapshot WHERE session_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            return CompactSnapshot.model_validate_json(row["snapshot_json"])
        except ValueError as exc:
            raise ContextStoreError(
                f"stored compact snapshot is invalid for session {session_id!r}"
            ) from exc
