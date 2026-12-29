"""Atomic compare-and-swap (CAS) compaction coordinator with rollback support."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Sequence

from .fact_registry import FactRegistry, RegistrySnapshot
from .types import (
    CompactionStrategy,
    FactRecord,
    FactScope,
    IntegrityReport,
    utc_now_iso,
)
from .validation import CalculationRule, validate_compaction_integrity


class VersionConflictError(RuntimeError):
    """Raised when a compaction commit targets a stale context version (CAS failure)."""

    def __init__(self, expected_version: int, current_version: int, scope: FactScope) -> None:
        self.expected_version = expected_version
        self.current_version = current_version
        self.scope = scope
        super().__init__(
            f"CAS version conflict for scope {scope.label()}: "
            f"expected version {expected_version}, current version is {current_version}."
        )


class IntegrityValidationError(RuntimeError):
    """Raised when compaction fails integrity validation and is rolled back."""

    def __init__(self, report: IntegrityReport, rollback_metadata: dict[str, Any]) -> None:
        self.report = report
        self.rollback_metadata = rollback_metadata
        title = (
            report.alert_payload["title"]
            if report.alert_payload
            else "CRITICAL: CONTEXT INTEGRITY FAILURE"
        )
        super().__init__(
            f"{title} ({len(report.critical_failures)} critical failure(s), "
            f"avg_score={report.average_score:.4f}); original context preserved."
        )


@dataclass(frozen=True)
class RollbackEntry:
    """Immutable record enabling deterministic rollback to a prior committed state."""

    snapshot_id: str
    version: int
    epoch: int
    context_payload: Any
    active_facts: tuple[FactRecord, ...]
    registry_snapshot: RegistrySnapshot | None
    reason: str
    created_at: str = field(default_factory=utc_now_iso)

    def to_metadata(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "version": self.version,
            "epoch": self.epoch,
            "fact_count": len(self.active_facts),
            "reason": self.reason,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class CompactionCommitResult:
    """Result returned on a successful atomic CAS compaction commit."""

    committed: bool
    previous_version: int
    new_version: int
    epoch: int
    strategy: CompactionStrategy
    report: IntegrityReport
    compact_reference: str
    rollback_snapshot_id: str
    committed_at: str = field(default_factory=utc_now_iso)


@dataclass
class _ScopeState:
    version: int = 0
    epoch: int = 0
    context_payload: Any = None
    active_facts: tuple[FactRecord, ...] = ()
    rollback_history: list[RollbackEntry] = field(default_factory=list)
    rejected_attempts: list[dict[str, Any]] = field(default_factory=list)


CompactionFn = Callable[
    [Any, tuple[FactRecord, ...]],
    tuple[Any, Sequence[FactRecord]],
]


class AtomicCompactionCoordinator:
    """Coordinates optimistic-concurrency (CAS) compaction with fail-closed rollback."""

    def __init__(self, registry: FactRegistry | None = None) -> None:
        self._registry = registry
        self._lock = threading.Lock()
        self._states: dict[tuple[str, str, str], _ScopeState] = {}
        self._snap_seq: int = 0

    def _get_state_locked(self, scope: FactScope) -> _ScopeState:
        key = scope.key()
        state = self._states.get(key)
        if state is None:
            state = _ScopeState()
            self._states[key] = state
        return state

    def _next_snapshot_id_locked(self) -> str:
        self._snap_seq += 1
        return f"rb_{self._snap_seq:06d}"

    def initialize(
        self,
        context_payload: Any,
        facts: Sequence[FactRecord],
        *,
        scope: FactScope | None = None,
    ) -> int:
        """Seed or reset a scope's baseline versioned context and facts."""
        eff_scope = scope or FactScope()
        with self._lock:
            state = self._get_state_locked(eff_scope)
            state.version += 1
            state.epoch += 1
            state.context_payload = context_payload
            state.active_facts = tuple(facts)
            snap_id = self._next_snapshot_id_locked()
            reg_snap = self._registry.snapshot(scope=eff_scope) if self._registry else None
            state.rollback_history.append(
                RollbackEntry(
                    snapshot_id=snap_id,
                    version=state.version,
                    epoch=state.epoch,
                    context_payload=state.context_payload,
                    active_facts=state.active_facts,
                    registry_snapshot=reg_snap,
                    reason="initialize",
                )
            )
            return state.version

    def get_version(self, scope: FactScope | None = None) -> int:
        eff_scope = scope or FactScope()
        with self._lock:
            return self._get_state_locked(eff_scope).version

    def get_epoch(self, scope: FactScope | None = None) -> int:
        eff_scope = scope or FactScope()
        with self._lock:
            return self._get_state_locked(eff_scope).epoch

    def get_context(self, scope: FactScope | None = None) -> Any:
        eff_scope = scope or FactScope()
        with self._lock:
            return self._get_state_locked(eff_scope).context_payload

    def get_active_facts(self, scope: FactScope | None = None) -> tuple[FactRecord, ...]:
        eff_scope = scope or FactScope()
        with self._lock:
            return self._get_state_locked(eff_scope).active_facts

    def get_rollback_history(self, scope: FactScope | None = None) -> list[dict[str, Any]]:
        eff_scope = scope or FactScope()
        with self._lock:
            return [entry.to_metadata() for entry in self._get_state_locked(eff_scope).rollback_history]

    def get_rejected_attempts(self, scope: FactScope | None = None) -> list[dict[str, Any]]:
        eff_scope = scope or FactScope()
        with self._lock:
            return list(self._get_state_locked(eff_scope).rejected_attempts)

    def compact_and_commit(
        self,
        *,
        expected_version: int,
        compaction_fn: CompactionFn,
        scope: FactScope | None = None,
        strategy: CompactionStrategy = CompactionStrategy.HYBRID,
        calculation_rules: Sequence[CalculationRule] | None = None,
        numerical_tolerance: Decimal = Decimal("0"),
    ) -> CompactionCommitResult:
        """Execute compaction optimistically, validate fail-closed, and commit via CAS.

        Raises:
            VersionConflictError: if another writer committed before this CAS swap.
            IntegrityValidationError: if validation fails; original state is untouched.
        """
        eff_scope = scope or FactScope()

        # Phase 1: capture baseline under lock.
        with self._lock:
            state = self._get_state_locked(eff_scope)
            if state.version != expected_version:
                raise VersionConflictError(expected_version, state.version, eff_scope)
            base_context = state.context_payload
            base_facts = state.active_facts
            base_epoch = state.epoch
            pre_reg_snapshot = self._registry.snapshot(scope=eff_scope) if self._registry else None

        # Phase 2: run candidate compaction and deterministic validation outside lock
        # so real concurrent compaction attempts race naturally against CAS commit.
        candidate_context, candidate_facts_seq = compaction_fn(base_context, base_facts)
        candidate_facts = tuple(candidate_facts_seq)

        all_lineage = (
            self._registry.get_all_facts(scope=eff_scope)
            if self._registry is not None
            else None
        )
        # Validate candidate facts against original facts; include superseded lineage
        # when checking version chains if the caller didn't alter historical records.
        report = validate_compaction_integrity(
            base_facts,
            candidate_facts,
            calculation_rules=calculation_rules,
            numerical_tolerance=numerical_tolerance,
            all_lineage_facts=(
                candidate_facts
                if all_lineage is None
                else _merge_lineage_with_candidate(all_lineage, candidate_facts)
            ),
        )

        # Phase 3: atomic compare-and-swap commit (or fail-closed rollback).
        with self._lock:
            state = self._get_state_locked(eff_scope)
            if state.version != expected_version:
                if pre_reg_snapshot is not None and self._registry is not None:
                    self._registry.restore(pre_reg_snapshot)
                raise VersionConflictError(expected_version, state.version, eff_scope)

            if not report.passed:
                if pre_reg_snapshot is not None and self._registry is not None:
                    self._registry.restore(pre_reg_snapshot)
                rollback_meta = {
                    "preserved_version": state.version,
                    "preserved_epoch": state.epoch,
                    "strategy": strategy.value,
                    "registry_snapshot_id": pre_reg_snapshot.snapshot_id if pre_reg_snapshot else None,
                    "reason": "integrity_validation_failed",
                    "alert_payload": report.alert_payload,
                    "timestamp": utc_now_iso(),
                }
                state.rejected_attempts.append(rollback_meta)
                raise IntegrityValidationError(report=report, rollback_metadata=rollback_meta)

            # Save pre-commit rollback snapshot before swapping state.
            snap_id = self._next_snapshot_id_locked()
            state.rollback_history.append(
                RollbackEntry(
                    snapshot_id=snap_id,
                    version=state.version,
                    epoch=base_epoch,
                    context_payload=base_context,
                    active_facts=base_facts,
                    registry_snapshot=pre_reg_snapshot,
                    reason=f"pre_commit_v{state.version + 1}",
                )
            )

            prev_version = state.version
            state.context_payload = candidate_context
            state.active_facts = candidate_facts
            state.version += 1
            state.epoch += 1

            compact_ref = (
                self._registry.render_compact_reference(scope=eff_scope)
                if self._registry is not None
                else f"[COMPACT_REF scope={eff_scope.label()} version={state.version} epoch={state.epoch} facts={len(candidate_facts)}]"
            )
            return CompactionCommitResult(
                committed=True,
                previous_version=prev_version,
                new_version=state.version,
                epoch=state.epoch,
                strategy=strategy,
                report=report,
                compact_reference=compact_ref,
                rollback_snapshot_id=snap_id,
            )

    def rollback(self, snapshot_id: str | None = None, *, scope: FactScope | None = None) -> int:
        """Roll back to the latest (or specified) snapshot while incrementing version."""
        eff_scope = scope or FactScope()
        with self._lock:
            state = self._get_state_locked(eff_scope)
            if not state.rollback_history:
                raise LookupError(f"No rollback snapshots available for scope {eff_scope.label()}.")
            target: RollbackEntry | None = None
            if snapshot_id is None:
                target = state.rollback_history[-1]
            else:
                for entry in reversed(state.rollback_history):
                    if entry.snapshot_id == snapshot_id:
                        target = entry
                        break
            if target is None:
                raise LookupError(
                    f"Rollback snapshot {snapshot_id!r} not found for scope {eff_scope.label()}."
                )

            if target.registry_snapshot is not None and self._registry is not None:
                self._registry.restore(target.registry_snapshot)
            state.context_payload = target.context_payload
            state.active_facts = target.active_facts
            state.version += 1
            state.epoch += 1
            return state.version


def _merge_lineage_with_candidate(
    registry_facts: Sequence[FactRecord],
    candidate_facts: Sequence[FactRecord],
) -> list[FactRecord]:
    """Keep superseded historical lineage while using candidate active facts for validation."""
    superseded = [f for f in registry_facts if f.status == "superseded"]
    return [*superseded, *candidate_facts]
