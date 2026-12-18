"""Reusable conformance checks for third-party runtime adapters."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Generic, TypeVar

from afu_context_core import (
    AsyncJobInfo,
    AsyncJobStatus,
    CompactResult,
    CompactUsage,
    ContextAdapter,
    ContextRequest,
)

NativeContextT = TypeVar("NativeContextT")
NativeResultT = TypeVar("NativeResultT")


class AdapterConformanceError(AssertionError):
    """Raised when an Adapter violates the public runtime contract."""


@dataclass(frozen=True)
class AdapterConformanceCase(Generic[NativeContextT]):
    native_context: NativeContextT
    expected_item_ids: tuple[str, ...]
    expected_required_ids: frozenset[str] = frozenset()
    expected_atomic_groups: dict[str, str] = field(default_factory=dict)
    expected_kinds: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AdapterConformanceReport(Generic[NativeResultT]):
    request: ContextRequest
    native_result: NativeResultT
    checks: tuple[str, ...]


def assert_adapter_conformance(
    adapter: ContextAdapter[NativeContextT, NativeResultT],
    case: AdapterConformanceCase[NativeContextT],
) -> AdapterConformanceReport[NativeResultT]:
    """Check deterministic mapping, protected IDs, atomic groups, and passthrough."""

    original = deepcopy(case.native_context)
    first = adapter.to_request(case.native_context)
    second = adapter.to_request(case.native_context)

    _require(case.native_context == original, "Adapter mutated its native input")
    _require(
        _request_signature(first) == _request_signature(second),
        "Adapter mapping is not deterministic",
    )
    _require(
        tuple(item.id for item in first.items) == case.expected_item_ids,
        "Adapter changed model-visible order or stable IDs",
    )
    required_ids = frozenset(item.id for item in first.items if item.required)
    _require(
        required_ids == case.expected_required_ids,
        f"required IDs differ: {sorted(required_ids)!r}",
    )
    atomic_groups = {
        item.id: item.atomic_group for item in first.items if item.atomic_group is not None
    }
    _require(
        atomic_groups == case.expected_atomic_groups,
        f"atomic groups differ: {atomic_groups!r}",
    )
    if case.expected_kinds:
        kinds = {item.id: str(item.kind) for item in first.items}
        _require(kinds == case.expected_kinds, f"item kinds differ: {kinds!r}")

    native_result = adapter.from_result(case.native_context, _passthrough_result(first))
    _require(case.native_context == original, "Adapter mutated input while mapping output")
    return AdapterConformanceReport(
        request=first,
        native_result=native_result,
        checks=(
            "native_input_immutable",
            "deterministic_mapping",
            "stable_item_order",
            "required_items",
            "atomic_groups",
            "item_kinds",
            "passthrough_result",
        ),
    )


def _passthrough_result(request: ContextRequest) -> CompactResult:
    items = [item.model_copy(deep=True) for item in request.items]
    return CompactResult(
        items=items,
        logical_items=[item.model_copy(deep=True) for item in request.items],
        usage=CompactUsage(
            input_tokens=0,
            output_tokens=0,
            saved_tokens=0,
            token_budget=request.token_budget,
        ),
        async_job=AsyncJobInfo(status=AsyncJobStatus.NOT_SCHEDULED),
    )


def _request_signature(request: ContextRequest) -> dict[str, object]:
    payload = request.model_dump(mode="json")
    for item in payload["items"]:
        item.pop("created_at", None)
    for artifact in payload["artifacts"]:
        artifact.pop("created_at", None)
    return payload


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AdapterConformanceError(message)
