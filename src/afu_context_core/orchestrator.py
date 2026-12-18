"""Declarative, invariant-safe strategy-plan execution."""

from __future__ import annotations

from collections.abc import Callable

from afu_context_core.artifacts import apply_artifact_patches
from afu_context_core.exceptions import StrategyExecutionError
from afu_context_core.invariants import validate_context_result
from afu_context_core.models import (
    ContextArtifact,
    ContextItem,
    ContextPatch,
    ContextRequest,
    ErrorPolicy,
    OrchestrationResult,
    PlanStep,
    StepExecution,
    StepStatus,
    StrategyPlan,
    StrategyResult,
)
from afu_context_core.strategy import StrategyRegistry

Predicate = Callable[[ContextRequest, list[ContextItem]], bool]


def _always(_: ContextRequest, __: list[ContextItem]) -> bool:
    return True


class StrategyOrchestrator:
    """Executes a sequential Phase-0 plan with predicates and fallbacks."""

    def __init__(
        self,
        registry: StrategyRegistry,
        predicates: dict[str, Predicate] | None = None,
    ) -> None:
        self._registry = registry
        self._predicates: dict[str, Predicate] = {"always": _always}
        if predicates:
            self._predicates.update(predicates)

    async def execute(
        self,
        request: ContextRequest,
        plan: StrategyPlan,
    ) -> OrchestrationResult:
        current = list(request.items)
        artifacts = list(request.artifacts)
        executions: list[StepExecution] = []
        patches: list[ContextPatch] = []

        for step in plan.steps:
            predicate = self._predicates.get(step.when)
            if predicate is None:
                raise StrategyExecutionError(f"predicate not found: {step.when}")
            if not predicate(request, current):
                executions.append(
                    StepExecution(
                        strategy=step.strategy,
                        status=StepStatus.SKIPPED,
                        selected_by=step.when,
                    )
                )
                continue

            try:
                strategy_name, result, status = await self._apply_step(
                    request=request.model_copy(update={"items": current, "artifacts": artifacts}),
                    items=current,
                    plan_stage=str(plan.stage),
                    step=step,
                )
            except Exception as exc:
                if step.on_error == ErrorPolicy.CONTINUE:
                    executions.append(
                        StepExecution(
                            strategy=step.strategy,
                            status=StepStatus.FAILED,
                            selected_by=step.when,
                            error=str(exc),
                        )
                    )
                    continue
                raise StrategyExecutionError(f"strategy {step.strategy!r} failed") from exc

            validate_context_result(request.items, result.items)
            current = result.items
            artifacts = _merge_artifacts(artifacts, result.artifacts)
            artifacts = apply_artifact_patches(artifacts, result.patches)
            patches.extend(result.patches)
            executions.append(
                StepExecution(
                    strategy=strategy_name,
                    status=status,
                    selected_by=step.when,
                    decisions=result.decisions,
                    artifacts=result.artifacts,
                    patches=result.patches,
                )
            )

        return OrchestrationResult(
            items=current,
            artifacts=artifacts,
            executions=executions,
            patches=patches,
        )

    async def _apply_step(
        self,
        request: ContextRequest,
        items: list[ContextItem],
        plan_stage: str,
        step: PlanStep,
    ) -> tuple[str, StrategyResult, StepStatus]:
        primary = self._registry.get(step.strategy)
        if str(primary.metadata.stage) != plan_stage:
            raise StrategyExecutionError(
                f"strategy {step.strategy!r} belongs to stage "
                f"{primary.metadata.stage!r}, not {plan_stage!r}"
            )
        try:
            result = await primary.apply(request, list(items))
            return step.strategy, result, StepStatus.COMPLETED
        except Exception as primary_error:
            if step.fallback is None:
                raise
            fallback = self._registry.get(step.fallback)
            if str(fallback.metadata.stage) != plan_stage:
                raise StrategyExecutionError(
                    f"fallback {step.fallback!r} has the wrong stage"
                ) from primary_error
            result = await fallback.apply(request, list(items))
            return step.fallback, result, StepStatus.FALLBACK


def _merge_artifacts(
    current: list[ContextArtifact],
    updates: list[ContextArtifact],
) -> list[ContextArtifact]:
    """Apply artifact deltas while retaining lineage from earlier steps."""

    merged = {artifact.id: artifact for artifact in current}
    order = [artifact.id for artifact in current]
    for artifact in updates:
        if artifact.id not in merged:
            order.append(artifact.id)
        merged[artifact.id] = artifact
    return [merged[artifact_id] for artifact_id in order]
