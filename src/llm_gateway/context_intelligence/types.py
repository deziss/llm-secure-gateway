"""Core types for the Context Integrity Engine.

Defines typed context segments, immutable fact records with provenance and
versioning, compaction strategies, and fail-closed integrity validation reports.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Literal


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def stable_hash(value: str) -> str:
    """Compute a deterministic SHA-256 hex digest for text content."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def serialize_value(value: Any) -> Any:
    """Convert values (including Decimal) into JSON-safe exact representations."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, tuple):
        return [serialize_value(v) for v in value]
    if isinstance(value, list):
        return [serialize_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): serialize_value(v) for k, v in value.items()}
    return value


def canonical_value_key(value: Any) -> str:
    """Return an exact canonical string representation for equality checks.

    Decimals are normalized mathematically (so Decimal('450') == Decimal('450.00'))
    without ever converting through IEEE-754 float.
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return f"bool:{'true' if value else 'false'}"
    if isinstance(value, Decimal):
        normalized = value.normalize()
        if normalized == 0:
            return "dec:0"
        return f"dec:{format(normalized, 'f')}"
    if isinstance(value, int):
        return f"dec:{format(Decimal(value).normalize(), 'f')}"
    if isinstance(value, float):
        try:
            d = Decimal(str(value)).normalize()
            if d == 0:
                return "dec:0"
            return f"dec:{format(d, 'f')}"
        except InvalidOperation:
            return f"str:{value}"
    if isinstance(value, (dict, list)):
        return "json:" + json.dumps(serialize_value(value), sort_keys=True, separators=(",", ":"))
    return f"str:{str(value).strip()}"


class SegmentType(str, Enum):
    """Semantic classification for segments of an LLM context payload."""

    CONVERSATION = "conversation"
    INSTRUCTION = "instruction"
    STRUCTURED_DATA = "structured_data"
    NUMERICAL_FACT = "numerical_fact"
    ENTITY_RELATIONSHIP = "entity_relationship"
    RAG_EVIDENCE = "rag_evidence"
    TOOL_OUTPUT = "tool_output"
    DECISION = "decision"
    CODE = "code"
    ERROR = "error"
    AGENT_STATE = "agent_state"


class CompactionStrategy(str, Enum):
    """Allowed compaction strategies per segment classification."""

    SEMANTIC = "semantic"
    STRUCTURED = "structured"
    EVIDENCE_PRESERVING = "evidence_preserving"
    HYBRID = "hybrid"
    NO_COMPACTION = "no_compaction"


class ValidationSeverity(str, Enum):
    """Severity level for integrity validation findings."""

    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    WARNING = "WARNING"
    INFO = "INFO"


FactStatus = Literal["active", "superseded"]


@dataclass(frozen=True)
class SourceRef:
    """Immutable provenance pointer tying a segment or fact back to its source."""

    document_id: str
    chunk_id: str | None = None
    page: int | None = None
    message_index: int | None = None
    segment_id: str | None = None
    content_hash: str | None = None

    def is_valid(self) -> bool:
        """A source reference is valid iff it identifies a non-empty document."""
        return isinstance(self.document_id, str) and bool(self.document_id.strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "chunk_id": self.chunk_id,
            "page": self.page,
            "message_index": self.message_index,
            "segment_id": self.segment_id,
            "content_hash": self.content_hash,
        }


@dataclass(frozen=True)
class FactScope:
    """Tenant/session/agent isolation scope for facts and atomic commits."""

    owner_id: str = "default"
    session_id: str = "default"
    agent_id: str = "default"

    def key(self) -> tuple[str, str, str]:
        return (self.owner_id, self.session_id, self.agent_id)

    def label(self) -> str:
        return f"{self.owner_id}/{self.session_id}/{self.agent_id}"


@dataclass(frozen=True)
class ContextSegment:
    """A typed, content-addressed chunk produced by the context classifier."""

    segment_id: str
    segment_type: SegmentType
    content: str
    role: str = "user"
    source: SourceRef | None = None
    recommended_strategy: CompactionStrategy = CompactionStrategy.HYBRID
    metadata: dict[str, Any] = field(default_factory=dict)
    content_hash: str = ""

    def __post_init__(self) -> None:
        if not self.content_hash:
            object.__setattr__(self, "content_hash", stable_hash(self.content))

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "segment_type": self.segment_type.value,
            "content": self.content,
            "role": self.role,
            "source": self.source.to_dict() if self.source else None,
            "recommended_strategy": self.recommended_strategy.value,
            "metadata": serialize_value(self.metadata),
            "content_hash": self.content_hash,
        }


@dataclass(frozen=True)
class FactRecord:
    """Immutable, versioned, provenance-backed atomic fact record."""

    fact_id: str
    entity_id: str
    attribute: str
    value: Any
    data_type: str
    unit: str | None = None
    source: SourceRef | None = None
    relationship_id: str | None = None
    version: int = 1
    status: FactStatus = "active"
    corrected_by: str | None = None
    created_at: str = field(default_factory=utc_now_iso)
    immutable: bool = True
    owner_id: str = "default"
    session_id: str = "default"
    agent_id: str = "default"
    dataset_id: str | None = None
    entity_label: str | None = None

    def __post_init__(self) -> None:
        if self.immutable is not True:
            raise ValueError("FactRecord must be immutable (immutable=True).")
        if self.version < 1:
            raise ValueError(f"FactRecord version must be >= 1, got {self.version}.")
        if self.status not in ("active", "superseded"):
            raise ValueError(f"Invalid FactRecord status: {self.status!r}.")

    @property
    def scope(self) -> FactScope:
        return FactScope(
            owner_id=self.owner_id,
            session_id=self.session_id,
            agent_id=self.agent_id,
        )

    @property
    def binding_key(self) -> tuple[str, str]:
        return (self.entity_id, self.attribute)

    @property
    def scoped_binding_key(self) -> tuple[str, str, str, str, str]:
        return (self.owner_id, self.session_id, self.agent_id, self.entity_id, self.attribute)

    def as_decimal(self) -> Decimal | None:
        """Parse numeric values into exact Decimal without float rounding drift."""
        if isinstance(self.value, bool) or self.value is None:
            return None
        if isinstance(self.value, Decimal):
            return self.value
        if isinstance(self.value, int):
            return Decimal(self.value)
        if isinstance(self.value, float):
            return Decimal(str(self.value))
        if isinstance(self.value, str):
            cleaned = self.value.strip().replace(",", "")
            if not cleaned:
                return None
            try:
                return Decimal(cleaned)
            except InvalidOperation:
                return None
        return None

    def is_numerical(self) -> bool:
        """Return True if this fact represents a numerical quantity."""
        if self.data_type in ("decimal", "integer", "int", "float", "number", "currency", "percent"):
            return True
        return self.as_decimal() is not None and not isinstance(self.value, bool)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "entity_id": self.entity_id,
            "attribute": self.attribute,
            "value": serialize_value(self.value),
            "data_type": self.data_type,
            "unit": self.unit,
            "source": self.source.to_dict() if self.source else None,
            "relationship_id": self.relationship_id,
            "version": self.version,
            "status": self.status,
            "corrected_by": self.corrected_by,
            "created_at": self.created_at,
            "immutable": self.immutable,
            "owner_id": self.owner_id,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "dataset_id": self.dataset_id,
            "entity_label": self.entity_label,
        }


@dataclass(frozen=True)
class ValidationIssue:
    """Single deterministic integrity violation."""

    code: str
    severity: ValidationSeverity
    check_name: str
    message: str
    entity_id: str | None = None
    attribute: str | None = None
    fact_id: str | None = None
    expected: Any = None
    actual: Any = None
    source: SourceRef | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity.value,
            "check_name": self.check_name,
            "message": self.message,
            "entity_id": self.entity_id,
            "attribute": self.attribute,
            "fact_id": self.fact_id,
            "expected": serialize_value(self.expected),
            "actual": serialize_value(self.actual),
            "source": self.source.to_dict() if self.source else None,
        }


@dataclass(frozen=True)
class ValidationCheckResult:
    """Result of one deterministic validator."""

    check_name: str
    passed: bool
    score: float
    total_checked: int
    failed_count: int
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def critical_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(i for i in self.issues if i.severity == ValidationSeverity.CRITICAL)

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_name": self.check_name,
            "passed": self.passed,
            "score": self.score,
            "total_checked": self.total_checked,
            "failed_count": self.failed_count,
            "issues": [i.to_dict() for i in self.issues],
        }


@dataclass(frozen=True)
class IntegrityReport:
    """Aggregated fail-closed integrity verdict across all validators.

    Strict fail-closed invariant: a SINGLE CRITICAL issue MUST set
    ``passed=False`` even when ``average_score`` is 0.99+.
    """

    passed: bool
    average_score: float
    checks: tuple[ValidationCheckResult, ...]
    issues: tuple[ValidationIssue, ...]
    critical_failures: tuple[ValidationIssue, ...]
    alert_payload: dict[str, Any] | None = None
    generated_at: str = field(default_factory=utc_now_iso)

    @classmethod
    def from_checks(cls, checks: tuple[ValidationCheckResult, ...] | list[ValidationCheckResult]) -> IntegrityReport:
        check_tuple = tuple(checks)
        all_issues = tuple(issue for chk in check_tuple for issue in chk.issues)
        critical = tuple(i for i in all_issues if i.severity == ValidationSeverity.CRITICAL)
        avg_score = (
            sum(chk.score for chk in check_tuple) / len(check_tuple)
            if check_tuple
            else 1.0
        )
        # Strict fail-closed: any critical failure or failed check rejects the commit.
        passed = (len(critical) == 0) and all(chk.passed for chk in check_tuple)

        alert_payload: dict[str, Any] | None = None
        if not passed:
            failed_checks = [chk.check_name for chk in check_tuple if not chk.passed]
            mismatches = [
                {
                    "code": issue.code,
                    "severity": issue.severity.value,
                    "check": issue.check_name,
                    "entity_id": issue.entity_id,
                    "attribute": issue.attribute,
                    "fact_id": issue.fact_id,
                    "original": serialize_value(issue.expected),
                    "reconstructed": serialize_value(issue.actual),
                    "message": issue.message,
                }
                for issue in (critical or all_issues)
            ]
            alert_payload = {
                "title": "CRITICAL: CONTEXT INTEGRITY FAILURE",
                "severity": "CRITICAL" if critical else "HIGH",
                "verdict": "REJECTED",
                "average_score": round(avg_score, 6),
                "critical_failure_count": len(critical),
                "total_issue_count": len(all_issues),
                "failed_checks": failed_checks,
                "mismatches": mismatches,
            }

        return cls(
            passed=passed,
            average_score=avg_score,
            checks=check_tuple,
            issues=all_issues,
            critical_failures=critical,
            alert_payload=alert_payload,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "average_score": self.average_score,
            "checks": [c.to_dict() for c in self.checks],
            "issues": [i.to_dict() for i in self.issues],
            "critical_failures": [i.to_dict() for i in self.critical_failures],
            "alert_payload": self.alert_payload,
            "generated_at": self.generated_at,
        }
