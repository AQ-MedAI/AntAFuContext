"""Domain exceptions raised by the context engine."""


class AfuAcmError(Exception):
    """Base exception for afu_context."""


class DuplicateStrategyError(AfuAcmError):
    """Raised when two strategies register the same name."""


class StrategyNotFoundError(AfuAcmError):
    """Raised when a plan references an unavailable strategy."""


class StrategyExecutionError(AfuAcmError):
    """Raised when strategy execution cannot safely continue."""


class InvariantViolationError(AfuAcmError):
    """Raised when a strategy result violates a Core invariant."""


class UnresolvedArtifactError(AfuAcmError):
    """Raised when a materialized placeholder cannot resolve its artifact."""


class ContextStoreError(AfuAcmError):
    """Raised when reversible context cannot be persisted or restored safely."""
