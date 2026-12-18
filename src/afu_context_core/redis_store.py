"""Optional Redis persistence; import this module only after installing [redis].

All atomic operations address exactly one key, including on Redis Cluster.
No TTL, database deployment, global scans or key deletion are performed here.
"""

from __future__ import annotations

import hashlib
import inspect
import json
from collections.abc import Callable
from typing import Any

from redis import Redis
from redis.cluster import RedisCluster
from redis.exceptions import RedisError

from afu_context_core.exceptions import ContextStoreError
from afu_context_core.models import CompactSnapshot, ContextArtifact, ContextItem, SourceRef

_CAS = """
local current = redis.call('HGET', KEYS[1], 'id')
if (current or '') ~= ARGV[1] then return 0 end
redis.call('HSET', KEYS[1], 'id', ARGV[2], 'payload', ARGV[3])
return 1
"""
_IMMUTABLE = """
local current = redis.call('GET', KEYS[1])
if current then
    if current == ARGV[1] then return 1 else return 0 end
end
redis.call('SET', KEYS[1], ARGV[1])
return 1
"""
_ARTIFACT = """
local current = redis.call('HGET', KEYS[1], ARGV[1])
if current then
    if current == ARGV[2] then return 1 else return 0 end
end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2], 'latest', ARGV[2])
return 1
"""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _payload(value: ContextItem | ContextArtifact) -> str:
    return json.dumps(
        value.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


class RedisStore:
    """Implements ContextStore and AtomicCompactStore using a synchronous client.

    Inject redis.Redis or redis.cluster.RedisCluster configured for primary
    reads. Injected clients remain owned by the host; from_url clients are owned
    by this store. Remote operations are synchronous and need bounded timeouts.
    """

    def __init__(self, client: Redis | RedisCluster, *, namespace: str) -> None:
        if not namespace.strip():
            raise ValueError("namespace must not be empty")
        if inspect.iscoroutinefunction(client.execute_command):
            raise TypeError("RedisStore requires a synchronous redis-py client")
        self.client = client
        self._namespace = _digest(namespace)
        self.provider = f"afu_context.compact.redis:{self._namespace}"
        self._owns_client = False

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        namespace: str,
        cluster: bool = False,
        socket_timeout: float = 2.0,
        socket_connect_timeout: float = 2.0,
    ) -> RedisStore:
        """Connect to an existing service. TLS/auth can be specified in the URL."""
        if min(socket_timeout, socket_connect_timeout) <= 0:
            raise ValueError("Redis timeouts must be positive")
        if not namespace.strip():
            raise ValueError("namespace must not be empty")
        try:
            client = (RedisCluster if cluster else Redis).from_url(
                url,
                decode_responses=False,
                socket_timeout=socket_timeout,
                socket_connect_timeout=socket_connect_timeout,
            )
        except RedisError:
            raise ContextStoreError("Redis connection initialization failed") from None
        store = cls(client, namespace=namespace)
        store._owns_client = True
        return store

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _key(self, kind: str, identity: str) -> str:
        # No raw session IDs, item IDs or caller-controlled hash tags in keys.
        return f"afu_context:{self._namespace}:{kind}:{_digest(identity)}"

    def _command(self, *args: Any) -> Any:
        try:
            # RedisCluster's raw command dispatch is not fully typed in redis-py.
            execute: Callable[..., Any] = self.client.execute_command
            return execute(*args)
        except RedisError:
            # Do not expose URLs, credentials or payloads via normal diagnostics.
            raise ContextStoreError("Redis storage operation failed") from None

    def put_item(self, item: ContextItem) -> SourceRef:
        payload = _payload(item)
        version = _digest(payload)
        key = self._key("source", json.dumps([item.id, version]))
        if self._command("EVAL", _IMMUTABLE, 1, key, payload) != 1:
            raise ContextStoreError("Redis source persistence conflict")
        return SourceRef(provider=self.provider, source_id=item.id, version=version)

    def get_item(self, source: SourceRef) -> ContextItem:
        if source.provider != self.provider or not source.version:
            raise ContextStoreError("unsupported Redis recovery reference")
        payload = self._command(
            "GET",
            self._key(
                "source",
                json.dumps(
                    [
                        source.source_id,
                        source.version,
                    ]
                ),
            ),
        )
        if payload is None:
            raise ContextStoreError("Redis recovery source not found")
        try:
            text = payload.decode() if isinstance(payload, bytes) else payload
            if _digest(text) != source.version:
                raise ValueError("source checksum mismatch")
            item = ContextItem.model_validate_json(text)
            if item.id != source.source_id:
                raise ValueError("source ID mismatch")
            return item
        except (ValueError, TypeError):
            raise ContextStoreError("invalid Redis source payload") from None

    def put_artifact(self, artifact: ContextArtifact) -> None:
        payload = _payload(artifact)
        if (
            self._command(
                "EVAL", _ARTIFACT, 1, self._key("artifact", artifact.id), _digest(payload), payload
            )
            != 1
        ):
            raise ContextStoreError("Redis artifact persistence conflict")

    def get_artifact(self, artifact_id: str) -> ContextArtifact | None:
        payload = self._command("HGET", self._key("artifact", artifact_id), "latest")
        if payload is None:
            return None
        try:
            artifact = ContextArtifact.model_validate_json(payload)
            if artifact.id != artifact_id:
                raise ValueError("artifact ID mismatch")
            return artifact
        except (ValueError, TypeError):
            raise ContextStoreError("invalid Redis artifact payload") from None

    def get_latest_snapshot(self, session_id: str) -> CompactSnapshot | None:
        payload = self._command("HGET", self._key("snapshot", session_id), "payload")
        if payload is None:
            return None
        try:
            snapshot = CompactSnapshot.model_validate_json(payload)
            if snapshot.session_id != session_id:
                raise ValueError("snapshot session mismatch")
            return snapshot
        except (ValueError, TypeError):
            raise ContextStoreError("invalid Redis snapshot payload") from None

    def compare_and_set_snapshot(self, snapshot: CompactSnapshot, expected_id: str | None) -> bool:
        return bool(
            self._command(
                "EVAL",
                _CAS,
                1,
                self._key("snapshot", snapshot.session_id),
                expected_id or "",
                snapshot.id,
                snapshot.model_dump_json(),
            )
        )

    def put_snapshot(self, snapshot: CompactSnapshot) -> None:
        """Seed a new session only; ongoing publication must use explicit CAS."""
        current = self.get_latest_snapshot(snapshot.session_id)
        if current is not None and current == snapshot:
            return
        if current is not None or not self.compare_and_set_snapshot(snapshot, None):
            raise ContextStoreError("use compare_and_set_snapshot to replace a Redis snapshot")
