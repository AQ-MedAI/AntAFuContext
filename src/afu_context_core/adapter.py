"""Framework adapter protocol for the public plugin boundary."""

from __future__ import annotations

from typing import Protocol, TypeVar, runtime_checkable

from afu_context_core.models import CompactResult, ContextRequest

NativeContextT = TypeVar("NativeContextT", contravariant=True)
NativeResultT = TypeVar("NativeResultT", covariant=True)


@runtime_checkable
class ContextAdapter(Protocol[NativeContextT, NativeResultT]):
    """Translate one host context into and out of the stable Compact protocol."""

    def to_request(self, native_context: NativeContextT) -> ContextRequest: ...

    def from_result(
        self,
        native_context: NativeContextT,
        result: CompactResult,
    ) -> NativeResultT: ...
