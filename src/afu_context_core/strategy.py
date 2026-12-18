"""Strategy SPI and registry."""

from __future__ import annotations

import inspect
from importlib.metadata import entry_points
from typing import Protocol, runtime_checkable

from afu_context_core.exceptions import DuplicateStrategyError, StrategyNotFoundError
from afu_context_core.models import ContextItem, ContextRequest, StrategyMetadata, StrategyResult

ENTRY_POINT_GROUP = "afu_context.compact.strategies"


@runtime_checkable
class ContextStrategy(Protocol):
    """A side-effect-free context Compact strategy."""

    metadata: StrategyMetadata

    async def apply(
        self,
        request: ContextRequest,
        items: list[ContextItem],
    ) -> StrategyResult: ...


class StrategyRegistry:
    """Registers built-in strategies and discovers third-party entry points."""

    def __init__(self) -> None:
        self._strategies: dict[str, ContextStrategy] = {}

    def register(self, strategy: ContextStrategy) -> None:
        if not isinstance(strategy, ContextStrategy):
            raise TypeError("strategy must implement ContextStrategy")
        name = strategy.metadata.name
        if name in self._strategies:
            raise DuplicateStrategyError(f"strategy already registered: {name}")
        self._strategies[name] = strategy

    def discover(self, group: str | None = None) -> None:
        """Discover strategies from the public entry-point group."""

        selected_group = group or ENTRY_POINT_GROUP
        for entry_point in entry_points().select(group=selected_group):
            loaded = entry_point.load()
            strategy = loaded() if inspect.isclass(loaded) else loaded
            if not isinstance(strategy, ContextStrategy):
                raise TypeError(
                    f"entry point {entry_point.name!r} does not implement ContextStrategy"
                )
            if strategy.metadata.name not in self._strategies:
                self.register(strategy)

    def get(self, name: str) -> ContextStrategy:
        try:
            return self._strategies[name]
        except KeyError as exc:
            raise StrategyNotFoundError(f"strategy not found: {name}") from exc

    def list(self) -> tuple[StrategyMetadata, ...]:
        return tuple(self._strategies[name].metadata for name in sorted(self._strategies))

    def __contains__(self, name: object) -> bool:
        return name in self._strategies
