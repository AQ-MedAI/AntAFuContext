"""Local persistence for reversible context artifacts and their source items."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from afu_context_core.exceptions import ContextStoreError
from afu_context_core.models import ContextArtifact, ContextItem, SourceRef

SQLITE_CONTEXT_PROVIDER = "afu_context.compact.sqlite"


@runtime_checkable
class SourceResolver(Protocol):
    """Resolve a typed source reference without owning its backing system."""

    def get_item(self, source: SourceRef) -> ContextItem: ...


@runtime_checkable
class ContextStore(SourceResolver, Protocol):
    """Persistence seam used by Compact without owning host lifecycle."""

    def put_item(self, item: ContextItem) -> SourceRef: ...

    def put_artifact(self, artifact: ContextArtifact) -> None: ...

    def get_artifact(self, artifact_id: str) -> ContextArtifact | None: ...


class SourceResolverRegistry:
    """Route SourceRefs to host-provided resolvers by provider name."""

    def __init__(self) -> None:
        self._resolvers: dict[str, SourceResolver] = {}

    def register(self, provider: str, resolver: SourceResolver) -> None:
        if not provider:
            raise ValueError("source provider must not be empty")
        if provider in self._resolvers:
            raise ValueError(f"source resolver already registered: {provider!r}")
        self._resolvers[provider] = resolver

    def get_item(self, source: SourceRef) -> ContextItem:
        resolver = self._resolvers.get(source.provider)
        if resolver is None:
            raise ContextStoreError(f"source resolver not found for provider {source.provider!r}")
        return resolver.get_item(source)


class SQLiteContextStore:
    """Dependency-free local store for append-only source versions.

    Reusing an item or artifact ID with different content creates another
    append-only version instead of overwriting earlier evidence.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock, self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS context_source (
                    source_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    item_json TEXT NOT NULL,
                    PRIMARY KEY (source_id, version)
                );
                CREATE TABLE IF NOT EXISTS context_artifact (
                    artifact_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    artifact_json TEXT NOT NULL,
                    PRIMARY KEY (artifact_id, version)
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> SQLiteContextStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def put_item(self, item: ContextItem) -> SourceRef:
        payload = _stable_json(item.model_dump(mode="json"))
        version = hashlib.sha256(payload.encode()).hexdigest()
        source = SourceRef(
            provider=SQLITE_CONTEXT_PROVIDER,
            source_id=item.id,
            version=version,
        )
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT OR IGNORE INTO context_source(source_id, version, item_json) "
                "VALUES (?, ?, ?)",
                (source.source_id, source.version, payload),
            )
            stored = self._connection.execute(
                "SELECT item_json FROM context_source WHERE source_id = ? AND version = ?",
                (source.source_id, source.version),
            ).fetchone()
        if stored is None or stored["item_json"] != payload:
            raise ContextStoreError(f"source persistence conflict: {item.id!r}")
        return source

    def get_item(self, source: SourceRef) -> ContextItem:
        if source.provider != SQLITE_CONTEXT_PROVIDER or source.version is None:
            raise ContextStoreError(f"unsupported recovery reference: {source.model_dump()!r}")
        with self._lock:
            row = self._connection.execute(
                "SELECT item_json FROM context_source WHERE source_id = ? AND version = ?",
                (source.source_id, source.version),
            ).fetchone()
        if row is None:
            raise ContextStoreError(
                f"recovery source not found: {source.source_id!r}@{source.version!r}"
            )
        try:
            return ContextItem.model_validate_json(row["item_json"])
        except ValueError as exc:
            raise ContextStoreError(f"stored source is invalid: {source.source_id!r}") from exc

    def put_artifact(self, artifact: ContextArtifact) -> None:
        payload = _stable_json(artifact.model_dump(mode="json"))
        version = hashlib.sha256(payload.encode()).hexdigest()
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT OR IGNORE INTO context_artifact(artifact_id, version, artifact_json) "
                "VALUES (?, ?, ?)",
                (artifact.id, version, payload),
            )
            stored = self._connection.execute(
                "SELECT artifact_json FROM context_artifact WHERE artifact_id = ? AND version = ?",
                (artifact.id, version),
            ).fetchone()
        if stored is None or stored["artifact_json"] != payload:
            raise ContextStoreError(f"artifact persistence conflict: {artifact.id!r}")

    def get_artifact(self, artifact_id: str) -> ContextArtifact | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT artifact_json FROM context_artifact WHERE artifact_id = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (artifact_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            return ContextArtifact.model_validate_json(row["artifact_json"])
        except ValueError as exc:
            raise ContextStoreError(f"stored artifact is invalid: {artifact_id!r}") from exc


def restore_artifact_sources(
    artifact: ContextArtifact,
    store: SourceResolver,
) -> list[ContextItem]:
    """Restore byte-equivalent typed sources in recorded artifact order."""

    restored: list[ContextItem] = []
    seen: set[tuple[str, str, str | None]] = set()
    for source in artifact.recovery_refs:
        key = (source.provider, source.source_id, source.version)
        if key in seen:
            continue
        seen.add(key)
        restored.append(store.get_item(source))
    return restored


def persist_sources(
    items: Sequence[ContextItem],
    store: ContextStore,
) -> list[SourceRef]:
    """Persist sources before lossy transformation and return recovery refs."""

    return [store.put_item(item.model_copy(deep=True)) for item in items]


def _stable_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
