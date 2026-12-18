"""Versioned JSON Schemas for language-neutral runtime integrations."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from pydantic import BaseModel

from afu_context_core.models import (
    CompactResult,
    CompactSnapshot,
    ContextArtifact,
    ContextRequest,
)

PROTOCOL_SCHEMA_VERSION = "1"
_SCHEMA_BASE = "https://afu-context.dev/schema/v1"
_SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "context-artifact.schema.json": ContextArtifact,
    "context-request.schema.json": ContextRequest,
    "compact-result.schema.json": CompactResult,
    "compact-snapshot.schema.json": CompactSnapshot,
}


def protocol_schemas() -> dict[str, dict[str, Any]]:
    """Return independent, deterministic JSON Schemas for protocol v1."""

    schemas: dict[str, dict[str, Any]] = {}
    for filename, model in _SCHEMA_MODELS.items():
        schema = deepcopy(model.model_json_schema(mode="serialization"))
        schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
        schema["$id"] = f"{_SCHEMA_BASE}/{filename}"
        schemas[filename] = schema
    return schemas
