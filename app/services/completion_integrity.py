"""COMPLETE data-integrity state machine for the incremental price audit.

WP6 implementation of ``CNNC_PHASE1_COMPLETE_STATE_MACHINE_20261209.md``.

The module is pure (stdlib only) so both finalize paths, the store layer and
the read-only status projection can share one evaluator without importing the
workflow modules (avoiding import cycles).

Design invariants (non-negotiable, see the spec):

* ``COMPLETE`` requires **all four** frozen-snapshot counts to be zero:
  ``remote_incomplete``, ``unresolved_remote_tasks``, ``unaccounted_input_rows``,
  ``missing_price_rows``.
* ``COMPLETE_WITH_EXCEPTIONS`` is the **only** accepted-gap state.  It requires
  a fully validated, operator-authored missing-price exception covering exactly
  the missing-price record set; the other three counts must still be zero.
  Remote / unaccounted gaps can never be excused.
* ``BLOCKED`` is fail-closed and carries an explicit ``reason_code``.
* The four frozen counts must be **proven**: the only accepted shape is a
  mapping carrying exactly the four :data:`COUNT_KEYS` as exact non-negative
  ``int`` values (``bool`` is not an ``int`` here).  Missing keys, non-mapping
  payloads, ``None``/bool/float/str/negative values and unknown extra keys are
  UNPROVEN and classify as a BLOCKED ``COMPLETENESS_COUNTS_UNPROVEN`` decision;
  they are never silently converted to zero, so no unproven payload can ever be
  COMPLETE (and the observe-mode switch cannot override it).
* ``COMPLETE_LEGACY_UNVERIFIED`` describes a FINALIZED batch whose durable
  metrics predate completeness evidence; it is never counted as COMPLETE.
* No code path may invent/auto-approve an exception.

``CNNC_COMPLETE_INTEGRITY_MODE`` defaults to ``enforce`` (intentional deviation
from the design document's provisional ``observe`` default: the acceptance
criteria require COMPLETE only with zero counts).  ``observe`` remains an
emergency operational switch: it logs a loud warning and lets finalize continue
for completeness-only failures while recording the blocked decision with
``enforced=False``.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
import re
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 1
KIND_MISSING_PRICE_EXCEPTION = "MISSING_PRICE_EXCEPTION"

MODE_ENV = "CNNC_COMPLETE_INTEGRITY_MODE"
MODE_ENFORCE = "enforce"
MODE_OBSERVE = "observe"
DEFAULT_MODE = MODE_ENFORCE
_VALID_MODES = frozenset({MODE_ENFORCE, MODE_OBSERVE})

STATE_COMPLETE = "COMPLETE"
STATE_COMPLETE_WITH_EXCEPTIONS = "COMPLETE_WITH_EXCEPTIONS"
STATE_BLOCKED = "BLOCKED"
STATE_WAITING_USER = "WAITING_USER"
STATE_ACTIVE = "ACTIVE"
STATE_COMPLETE_LEGACY_UNVERIFIED = "COMPLETE_LEGACY_UNVERIFIED"

PUBLICATION_STATES = frozenset({STATE_COMPLETE, STATE_COMPLETE_WITH_EXCEPTIONS})
BLOCKED_STATES = frozenset({STATE_BLOCKED})

REASON_MISSING_PRICE_THRESHOLD_EXCEEDED = "MISSING_PRICE_THRESHOLD_EXCEEDED"
REASON_EXCEPTION_COVERAGE_MISMATCH = "EXCEPTION_COVERAGE_MISMATCH"
REASON_STALE_EXCEPTION = "STALE_EXCEPTION"
REASON_UNACCOUNTED_INPUT_ROWS_UNPROVEN = "UNACCOUNTED_INPUT_ROWS_UNPROVEN"
REASON_REMOTE_INCOMPLETE_LIMIT_EXCEEDED = "REMOTE_INCOMPLETE_LIMIT_EXCEEDED"
REASON_UNRESOLVED_REMOTE_TASKS_LIMIT_EXCEEDED = "UNRESOLVED_REMOTE_TASKS_LIMIT_EXCEEDED"
REASON_UNACCOUNTED_INPUT_ROWS_LIMIT_EXCEEDED = "UNACCOUNTED_INPUT_ROWS_LIMIT_EXCEEDED"
#: Non-zero remote/unaccounted counts are never excusable, even when a legacy
#: ``max_*`` threshold would technically allow them: COMPLETE requires all four
#: counts to be exactly zero.
REASON_REMOTE_INCOMPLETE_NOT_ZERO = "REMOTE_INCOMPLETE_NOT_ZERO"
REASON_UNRESOLVED_REMOTE_TASKS_NOT_ZERO = "UNRESOLVED_REMOTE_TASKS_NOT_ZERO"
REASON_UNACCOUNTED_INPUT_ROWS_NOT_ZERO = "UNACCOUNTED_INPUT_ROWS_NOT_ZERO"
REASON_UNRECORDED_BUSINESS_SKIP = "UNRECORDED_BUSINESS_SKIP"
REASON_NON_TOLERABLE_BLOCKERS = "NON_TOLERABLE_BLOCKERS"
REASON_RECOVERY_EVIDENCE_DRIFT = "FORCE_FINALIZE_RECOVERY_EVIDENCE_DRIFT"
#: Alias used by the finalize workflow (explicit force-recovery wording).
REASON_FORCE_FINALIZE_RECOVERY_EVIDENCE_DRIFT = REASON_RECOVERY_EVIDENCE_DRIFT
REASON_LEGACY_UNVERIFIED = "COMPLETE_LEGACY_UNVERIFIED"
REASON_EXCEPTION_PROVIDED_WITHOUT_MISSING = "EXCEPTION_PROVIDED_WITHOUT_MISSING"
REASON_INVALID_EXCEPTION = "STALE_EXCEPTION"
#: The four frozen counts were not proven (missing/unknown/non-integer/negative
#: keys or values).  Fail-closed: an unproven count payload can never be
#: COMPLETE and cannot be overridden by the emergency observe mode.
REASON_COMPLETENESS_COUNTS_UNPROVEN = "COMPLETENESS_COUNTS_UNPROVEN"

BUSINESS_SKIP_CUSTOMER_ABSENT = "CUSTOMER_ABSENT_SKIPPED"
BUSINESS_SKIP_NO_LINK = "NO_LINK"
BUSINESS_SKIP_UNSUPPORTED_MALL = "UNSUPPORTED_MALL"
BUSINESS_SKIP_BUSINESS_NO_CRAWL = "BUSINESS_NO_CRAWL"
BUSINESS_SKIP_REASON_CODES = frozenset({
    BUSINESS_SKIP_CUSTOMER_ABSENT,
    BUSINESS_SKIP_NO_LINK,
    BUSINESS_SKIP_UNSUPPORTED_MALL,
    BUSINESS_SKIP_BUSINESS_NO_CRAWL,
})

COUNT_KEYS = (
    "remote_incomplete",
    "unresolved_remote_tasks",
    "unaccounted_input_rows",
    "missing_price_rows",
)

THRESHOLD_KEYS = (
    "max_remote_incomplete",
    "max_unresolved_remote_tasks",
    "max_unaccounted_input_rows",
    "max_missing_price_rows",
)

_RECORD_REQUIRED_FIELDS = ("record_id", "document_id", "sku_id", "ext_url", "reason_code")


class MissingPriceExceptionError(ValueError):
    """An operator exception file is unusable; never auto-repaired."""

    def __init__(self, reason_code: str, message: str) -> None:
        self.reason_code = reason_code
        super().__init__(f"{reason_code}: {message}")


class CountsUnprovenError(ValueError):
    """The four frozen completeness counts are not proven.

    Raised by the strict :func:`normalize_counts` prover; never caught to
    fabricate zeros.  Decision-producing paths (:func:`assess_completeness`,
    :func:`decision_from_metrics`) convert it into an explicit BLOCKED
    ``COMPLETENESS_COUNTS_UNPROVEN`` state instead of raising.
    """

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(str(problem) for problem in problems)
        super().__init__(
            "completeness counts are not proven: " + "; ".join(self.problems)
        )


# ---------------------------------------------------------------------------
# mode
# ---------------------------------------------------------------------------

_MODE_WARNED = False


def integrity_mode() -> str:
    """Return the effective mode; ``enforce`` unless explicitly switched."""
    global _MODE_WARNED
    raw = str(os.environ.get(MODE_ENV, DEFAULT_MODE) or "").strip().lower()
    if raw not in _VALID_MODES:
        print(
            f"[completeness] unknown {MODE_ENV}={raw!r}; using {DEFAULT_MODE}",
            file=sys.stderr,
        )
        raw = DEFAULT_MODE
    if raw == MODE_OBSERVE and not _MODE_WARNED:
        _MODE_WARNED = True
        print(
            "[completeness] WARNING: "
            f"{MODE_ENV}=observe — COMPLETE integrity gates are NOT enforced. "
            "This is an emergency operational switch only; published batches may "
            "contain accepted gaps recorded as BLOCKED with enforced=false.",
            file=sys.stderr,
        )
    return raw


def integrity_enforced() -> bool:
    return integrity_mode() == MODE_ENFORCE


# ---------------------------------------------------------------------------
# thresholds / decisions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompletenessThresholds:
    max_remote_incomplete: int = 0
    max_unresolved_remote_tasks: int = 0
    max_unaccounted_input_rows: int = 0
    max_missing_price_rows: int = 0

    def __post_init__(self) -> None:
        for key in THRESHOLD_KEYS:
            value = getattr(self, key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{key} must be a zero-or-positive integer")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> "CompletenessThresholds":
        if value is None:
            return cls()
        normalized: dict[str, int] = {}
        for key in THRESHOLD_KEYS:
            raw = value.get(key, 0)
            try:
                normalized[key] = int(raw or 0)
            except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
                raise ValueError(f"{key} is not an integer") from exc
        return cls(**normalized)

    def as_dict(self) -> dict[str, int]:
        return {key: int(getattr(self, key)) for key in THRESHOLD_KEYS}


def normalize_counts(counts: Mapping[str, Any] | None) -> dict[str, int]:
    """Prove the four frozen counts; never fabricate zeros.

    Fail-closed contract: the only *proven* shape is a mapping carrying exactly
    the four ``COUNT_KEYS`` with exact non-negative ``int`` values.  ``bool`` is
    rejected even though it subclasses ``int``, and numeric strings/floats are
    rejected even when they are numerically zero: a persisted/publication count
    must be a proven integer, never a coercion.

    Any other payload -- ``None``, a non-mapping, missing keys, unknown extra
    keys, ``None``/bool/float/str values or negatives -- raises
    :class:`CountsUnprovenError` (a ``ValueError``) listing the problems instead
    of silently turning unproven keys into 0.  Read-only consumers handling
    already-persisted blocks must go through :func:`decision_from_metrics`,
    which maps this error to a BLOCKED decision (never COMPLETE).
    """
    if counts is None:
        raise CountsUnprovenError(("counts payload is missing (None)",))
    if not isinstance(counts, Mapping):
        raise CountsUnprovenError(
            (f"counts payload must be a mapping, got {type(counts).__name__}",)
        )
    problems: list[str] = []
    normalized: dict[str, int] = {}
    for key in COUNT_KEYS:
        if key not in counts:
            problems.append(f"{key} is missing")
            continue
        raw = counts[key]
        if isinstance(raw, bool) or not isinstance(raw, int):
            problems.append(f"{key} is not an integer (got {type(raw).__name__})")
        elif raw < 0:
            problems.append(f"{key} is negative ({raw})")
        else:
            normalized[key] = raw
    unknown = sorted(str(key) for key in counts if key not in COUNT_KEYS)
    if unknown:
        problems.append("unknown count key(s): " + ", ".join(unknown))
    if problems:
        raise CountsUnprovenError(problems)
    return normalized


@dataclass(frozen=True)
class CompletenessDecision:
    """One evaluated integrity state for one frozen publication."""

    state: str
    reason_code: str | None
    counts: Mapping[str, int]
    thresholds: Mapping[str, int]
    blocker_text: str
    next_action: str
    exception_digest: Mapping[str, Any] | None = None
    input_scope: Mapping[str, Any] = field(default_factory=dict)
    business_skips: tuple[Mapping[str, Any], ...] = ()
    unrecorded_business_skips: int = 0
    enforced: bool = True
    mode: str = MODE_ENFORCE
    schema_version: int = SCHEMA_VERSION
    basis: str = "frozen_publication"
    counts_snapshot_id: int | None = None
    counts_observed_at: str | None = None

    @property
    def publishes(self) -> bool:
        return self.state in PUBLICATION_STATES

    @property
    def blocked(self) -> bool:
        return self.state == STATE_BLOCKED

    def as_completeness_block(self) -> dict[str, Any]:
        """The durable ``metrics_json.completeness`` structure (spec §5.5)."""
        block: dict[str, Any] = {
            "schema_version": self.schema_version,
            "state": self.state,
            "reason_code": self.reason_code,
            "counts": dict(self.counts),
            "thresholds": dict(self.thresholds),
            "input_scope": dict(self.input_scope),
            "business_skip_rows": len(self.business_skips),
            "unrecorded_business_skip_rows": int(self.unrecorded_business_skips),
            "blocker": self.blocker_text,
            "next_action": self.next_action,
            "enforced": bool(self.enforced),
            "mode": self.mode,
            "basis": self.basis,
            "counts_source": "frozen_publication",
        }
        if self.counts_snapshot_id is not None:
            block["counts_snapshot_id"] = int(self.counts_snapshot_id)
            block["frozen_snapshot_id"] = int(self.counts_snapshot_id)
        if self.counts_observed_at:
            block["counts_observed_at"] = str(self.counts_observed_at)
        if self.exception_digest is not None:
            block["exception"] = dict(self.exception_digest)
        if self.business_skips:
            block["business_skips"] = [dict(item) for item in self.business_skips]
        return block

    def as_flat_metrics(self) -> dict[str, Any]:
        """Backward-compatible flat keys for dashboards/tests (additive)."""
        return {
            "final_state": self.state,
            "remote_incomplete_job_count": int(self.counts.get("remote_incomplete", 0)),
            "unresolved_remote_task_count": int(self.counts.get("unresolved_remote_tasks", 0)),
            "unaccounted_input_rows": int(self.counts.get("unaccounted_input_rows", 0)),
            "missing_page_price_rows": int(self.counts.get("missing_price_rows", 0)),
            "business_skip_rows": len(self.business_skips),
            "input_scope_proven": bool(self.input_scope.get("proven", True)),
            **{key: int(self.thresholds.get(key, 0)) for key in THRESHOLD_KEYS},
        }

    def as_result_metadata(self) -> dict[str, Any]:
        """Compact mapping attached to RuntimeResult / CLI output."""
        summary = {
            "state": self.state,
            "reason_code": self.reason_code,
            "counts": dict(self.counts),
            "thresholds": dict(self.thresholds),
            "blocker": self.blocker_text,
            "enforced": bool(self.enforced),
            "mode": self.mode,
            "basis": self.basis,
        }
        if self.exception_digest is not None:
            summary["exception_sha256"] = self.exception_digest.get("id")
            summary["exception_records"] = int(
                self.exception_digest.get("record_count", 0) or 0
            )
        if self.input_scope:
            summary["input_scope"] = dict(self.input_scope)
        return summary


# ---------------------------------------------------------------------------
# exception file
# ---------------------------------------------------------------------------


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_c_drive(path: Path) -> bool:
    drive = path.drive or ""
    return drive.upper().startswith("C:")


def validate_exception_path(path: Path | str) -> Path:
    """Resolve an operator exception path with the spec's locality rules.

    The spec forbids C-drive and network (UNC) exception files.  A relative
    path is rejected too: it would resolve against whatever CWD the scheduled
    process happens to have, which is not an operator-locked artifact.
    """
    raw = str(path or "").strip()
    if not raw:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "exception file path is empty"
        )
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION,
            "exception file must be a local absolute path (network/UNC paths are not allowed)",
        )
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION,
            "exception file path must be absolute",
        )
    if _is_c_drive(candidate):
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "exception file must not live on the C: drive"
        )
    return candidate


def record_id_for(document_id: Any, sku_id: Any, ext_url: Any) -> str:
    """Canonical exception/business-skip record identity.

    ``document_id|sku_id|ext_url`` distinguishes same-document links that the
    stricter (document, url) business-row identity cannot separate.  An appended
    failed-link row may legitimately have no sku id; the URL still identifies it.
    """
    document = str(document_id or "").strip()
    sku = str(sku_id or "").strip()
    url = str(ext_url or "").strip()
    if not document or (not sku and not url):
        return ""
    return f"{document}|{sku}|{url}"


def business_skip_record_id(row: Mapping[str, Any]) -> str:
    return record_id_for(
        row.get("vCommodityId")
        or row.get("documentId")
        or row.get("document_id"),
        row.get("skuId") or row.get("sku_id"),
        row.get("extLink") or row.get("ext_url") or row.get("original_url"),
    )


def business_skip_reason_code(row: Mapping[str, Any]) -> str:
    explicit = str(row.get("__crawl_skip_reason") or "").strip().upper()
    if explicit in BUSINESS_SKIP_REASON_CODES:
        return explicit
    if not str(row.get("extLink") or row.get("ext_url") or row.get("original_url") or "").strip():
        return BUSINESS_SKIP_NO_LINK
    return BUSINESS_SKIP_BUSINESS_NO_CRAWL


@dataclass(frozen=True)
class MissingPriceException:
    """A fully validated operator-authored missing-price exception."""

    approved_by: str
    approved_at: str
    reason: str
    frozen_snapshot_id: int
    business_date: str
    max_missing_price_rows: int
    records: tuple[Mapping[str, Any], ...]
    manifest_sha256: str
    schema_version: int = SCHEMA_VERSION
    kind: str = KIND_MISSING_PRICE_EXCEPTION

    def record_ids(self) -> frozenset[str]:
        return frozenset(str(record["record_id"]).strip() for record in self.records)

    def digest(self) -> dict[str, Any]:
        return {
            "id": f"sha256:{self.manifest_sha256}",
            "kind": self.kind,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "reason": self.reason,
            "frozen_snapshot_id": int(self.frozen_snapshot_id),
            "business_date": self.business_date,
            "record_count": len(self.records),
            "records": [dict(record) for record in self.records],
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "reason": self.reason,
            "frozen_snapshot_id": int(self.frozen_snapshot_id),
            "business_date": self.business_date,
            "max_missing_price_rows": int(self.max_missing_price_rows),
            "records": [dict(record) for record in self.records],
            "manifest_sha256": self.manifest_sha256,
        }


def missing_price_records_sha256(records: Iterable[Mapping[str, Any]]) -> str:
    canonical = []
    for record in records:
        canonical.append(
            {
                "record_id": str(record.get("record_id") or "").strip(),
                "document_id": str(record.get("document_id") or "").strip(),
                "sku_id": str(record.get("sku_id") or "").strip(),
                "ext_url": str(record.get("ext_url") or "").strip(),
                "reason_code": str(record.get("reason_code") or "").strip(),
            }
        )
    canonical.sort(key=lambda item: item["record_id"])
    return _sha256_text(_canonical_json(canonical))


def load_missing_price_exception(
    path: Path | str,
    *,
    expected_sha256: str | None = None,
    expected_count: int | None = None,
) -> MissingPriceException:
    """Read and structurally validate one operator exception file.

    Missing-price exceptions are an **operator** authorisation artifact: the
    code never auto-generates, defaults or widens them.  Any inconsistency is a
    fail-closed ``STALE_EXCEPTION`` / ``EXCEPTION_COVERAGE_MISMATCH`` error.
    """
    exception_path = validate_exception_path(path)
    try:
        raw = exception_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, f"exception file is unreadable: {type(exc).__name__}"
        ) from exc
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "exception file is not valid JSON"
        ) from exc
    if not isinstance(document, Mapping):
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "exception file must be a JSON object"
        )
    if int(document.get("schema_version", 0) or 0) != SCHEMA_VERSION:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "unsupported exception schema_version"
        )
    if str(document.get("kind") or "") != KIND_MISSING_PRICE_EXCEPTION:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, f"exception kind must be {KIND_MISSING_PRICE_EXCEPTION}"
        )
    approved_by = str(document.get("approved_by") or "").strip()
    approved_at = str(document.get("approved_at") or "").strip()
    reason = str(document.get("reason") or "").strip()
    business_date = str(document.get("business_date") or "").strip()
    if not approved_by or not reason:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "approved_by and reason are required"
        )
    if not approved_at:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "approved_at is required"
        )
    try:
        datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "approved_at must be an ISO-8601 timestamp"
        ) from exc
    try:
        frozen_snapshot_id = int(document.get("frozen_snapshot_id"))
        declared_count = int(document.get("max_missing_price_rows"))
    except (TypeError, ValueError) as exc:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "frozen_snapshot_id/max_missing_price_rows must be ints"
        ) from exc
    if frozen_snapshot_id < 0 or declared_count < 0:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "frozen_snapshot_id/max_missing_price_rows must be >= 0"
        )
    raw_records = document.get("records")
    if not isinstance(raw_records, list):
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION, "records must be a JSON array"
        )
    records: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, raw_record in enumerate(raw_records):
        if not isinstance(raw_record, Mapping):
            raise MissingPriceExceptionError(
                REASON_STALE_EXCEPTION, f"records[{index}] must be an object"
            )
        for field_name in _RECORD_REQUIRED_FIELDS:
            if field_name not in raw_record:
                raise MissingPriceExceptionError(
                    REASON_STALE_EXCEPTION,
                    f"records[{index}] is missing {field_name}",
                )
        record = {
            field_name: str(raw_record.get(field_name) or "").strip()
            for field_name in _RECORD_REQUIRED_FIELDS
        }
        if not record["record_id"] or not record["document_id"]:
            raise MissingPriceExceptionError(
                REASON_STALE_EXCEPTION,
                f"records[{index}] has an empty record_id/document_id",
            )
        if not record["sku_id"] and not record["ext_url"]:
            raise MissingPriceExceptionError(
                REASON_STALE_EXCEPTION,
                f"records[{index}] needs a sku_id or ext_url",
            )
        if record["reason_code"] not in BUSINESS_SKIP_REASON_CODES and not record["reason_code"]:
            raise MissingPriceExceptionError(
                REASON_STALE_EXCEPTION, f"records[{index}] has an empty reason_code"
            )
        if record["record_id"] in seen:
            raise MissingPriceExceptionError(
                REASON_EXCEPTION_COVERAGE_MISMATCH,
                f"duplicate record_id in exception: {record['record_id']}",
            )
        seen.add(record["record_id"])
        records.append(record)
    if declared_count != len(records):
        raise MissingPriceExceptionError(
            REASON_EXCEPTION_COVERAGE_MISMATCH,
            "max_missing_price_rows does not equal len(records)",
        )
    computed_sha = missing_price_records_sha256(records)
    declared_sha = str(document.get("manifest_sha256") or "").strip().lower()
    declared_sha = declared_sha.removeprefix("sha256:")
    if declared_sha != computed_sha:
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION,
            "manifest_sha256 does not match the canonical records digest",
        )
    if expected_sha256 is not None:
        expected = str(expected_sha256).strip().lower().removeprefix("sha256:")
        if expected != computed_sha:
            raise MissingPriceExceptionError(
                REASON_STALE_EXCEPTION,
                "exception digest differs from --expected-exception-sha256",
            )
    if expected_count is not None and int(expected_count) != len(records):
        raise MissingPriceExceptionError(
            REASON_EXCEPTION_COVERAGE_MISMATCH,
            "exception record count differs from --expected-exception-count",
        )
    return MissingPriceException(
        approved_by=approved_by,
        approved_at=approved_at,
        reason=reason,
        frozen_snapshot_id=frozen_snapshot_id,
        business_date=business_date,
        max_missing_price_rows=declared_count,
        records=tuple(records),
        manifest_sha256=computed_sha,
    )


def validate_exception_coverage(
    exception: MissingPriceException,
    *,
    missing_record_ids: Iterable[str],
    frozen_snapshot_id: int | None,
    expected_sha256: str | None = None,
    expected_count: int | None = None,
) -> None:
    """Prove that one exception covers exactly the missing-price record set."""
    if expected_sha256 is not None:
        expected = str(expected_sha256).strip().lower().removeprefix("sha256:")
        if expected != exception.manifest_sha256:
            raise MissingPriceExceptionError(
                REASON_STALE_EXCEPTION,
                "exception digest differs from --expected-exception-sha256",
            )
    if expected_count is not None and int(expected_count) != len(exception.records):
        raise MissingPriceExceptionError(
            REASON_EXCEPTION_COVERAGE_MISMATCH,
            "exception record count differs from --expected-exception-count",
        )
    if frozen_snapshot_id is not None and int(exception.frozen_snapshot_id) != int(
        frozen_snapshot_id
    ):
        raise MissingPriceExceptionError(
            REASON_STALE_EXCEPTION,
            "exception frozen_snapshot_id does not match the frozen publication",
        )
    expected_rows = [
        str(record_id).strip()
        for record_id in missing_record_ids
        if str(record_id).strip()
    ]
    actual_rows = [str(record["record_id"]).strip() for record in exception.records]
    expected_counts = Counter(expected_rows)
    actual_counts = Counter(actual_rows)
    duplicated_missing = sorted(
        record_id for record_id, count in expected_counts.items() if count > 1
    )
    if duplicated_missing:
        # The exception schema requires unique record ids, so one approval can
        # never cover two missing rows that share a business identity (the 34
        # legitimate duplicate rows).  Fail closed instead of collapsing them.
        raise MissingPriceExceptionError(
            REASON_EXCEPTION_COVERAGE_MISMATCH,
            "duplicate missing-price row identity cannot be covered by unique "
            f"exception records: {duplicated_missing[:5]}",
        )
    if expected_counts != actual_counts:
        uncovered_rows = sum(
            max(0, count - actual_counts.get(record_id, 0))
            for record_id, count in expected_counts.items()
        )
        unexpected_rows = sum(
            max(0, count - expected_counts.get(record_id, 0))
            for record_id, count in actual_counts.items()
        )
        uncovered = sorted((expected_counts - actual_counts).elements())[:5]
        unexpected = sorted((actual_counts - expected_counts).elements())[:5]
        raise MissingPriceExceptionError(
            REASON_EXCEPTION_COVERAGE_MISMATCH,
            "exception records do not exactly cover the missing-price rows: "
            f"uncovered_rows={uncovered_rows} unexpected_rows={unexpected_rows} "
            f"uncovered={uncovered} unexpected={unexpected}",
        )


# ---------------------------------------------------------------------------
# evaluator
# ---------------------------------------------------------------------------


def _blocked(
    reason_code: str,
    blocker_text: str,
    *,
    counts: Mapping[str, int],
    thresholds: Mapping[str, int],
    next_action: str,
    exception_digest: Mapping[str, Any] | None = None,
    input_scope: Mapping[str, Any] | None = None,
    business_skips: Sequence[Mapping[str, Any]] = (),
    unrecorded_business_skips: int = 0,
) -> CompletenessDecision:
    return CompletenessDecision(
        state=STATE_BLOCKED,
        reason_code=reason_code,
        counts=dict(counts),
        thresholds=dict(thresholds),
        blocker_text=blocker_text,
        next_action=next_action,
        exception_digest=exception_digest,
        input_scope=dict(input_scope or {}),
        business_skips=tuple(dict(item) for item in business_skips),
        unrecorded_business_skips=int(unrecorded_business_skips),
        enforced=integrity_enforced(),
        mode=integrity_mode(),
    )


def assess_completeness(
    *,
    counts: Mapping[str, Any] | None,
    thresholds: CompletenessThresholds | Mapping[str, Any] | None = None,
    blockers: Mapping[str, int] | None = None,
    exception: MissingPriceException | None = None,
    exception_error: str | None = None,
    publication: bool = True,
    input_scope: Mapping[str, Any] | None = None,
    input_scope_proven: bool | None = None,
    business_skips: Sequence[Mapping[str, Any]] = (),
    unrecorded_business_skips: int = 0,
) -> CompletenessDecision:
    """The single COMPLETE evaluator used by normal and force finalize.

    Priority is the spec's §4.2 order: evidence/exception errors, hard blockers,
    the three never-excusable count gates, then missing price (COMPLETE / CWX /
    BLOCKED).  ``counts`` must be *proven* (see :func:`normalize_counts`); an
    unproven payload short-circuits to an enforced BLOCKED
    ``COMPLETENESS_COUNTS_UNPROVEN`` decision, so it can never be COMPLETE and
    is not overridable by the observe mode.

    The function itself is mode-independent; callers consult ``decision.enforced``
    / :func:`should_block_publication` to implement the emergency observe mode.
    """
    if isinstance(thresholds, CompletenessThresholds):
        limit_values = thresholds
    else:
        limit_values = CompletenessThresholds.from_mapping(thresholds)
    limits = limit_values.as_dict()
    scope = dict(input_scope or {})
    proven = scope.get("proven", True) if input_scope_proven is None else bool(input_scope_proven)
    scope["proven"] = bool(proven)
    skip_manifest = tuple(dict(item) for item in business_skips)
    try:
        normalized = normalize_counts(counts)
    except CountsUnprovenError as exc:
        # Unproven counts are a contract violation, not a tolerable operational
        # completeness gap: block unconditionally (`enforced=True`), so the
        # emergency observe mode can never turn unknown counts into a
        # publication.
        return CompletenessDecision(
            state=STATE_BLOCKED,
            reason_code=REASON_COMPLETENESS_COUNTS_UNPROVEN,
            counts={},
            thresholds=limits,
            blocker_text=f"frozen completeness counts are not proven: {exc}",
            next_action=(
                "freeze/rebuild the publication so the four frozen counts are "
                "known non-negative integers; do not publish"
            ),
            input_scope=scope,
            business_skips=skip_manifest,
            unrecorded_business_skips=int(unrecorded_business_skips),
            enforced=True,
            mode=integrity_mode(),
        )

    hard_blockers = {
        str(name): int(value)
        for name, value in (blockers or {}).items()
        if int(value or 0) > 0
    }

    def finish_blocked(reason_code: str, text: str, next_action: str) -> CompletenessDecision:
        return _blocked(
            reason_code,
            text,
            counts=normalized,
            thresholds=limits,
            next_action=next_action,
            exception_digest=exception.digest() if exception is not None else None,
            input_scope=scope,
            business_skips=skip_manifest,
            unrecorded_business_skips=unrecorded_business_skips,
        )

    if exception_error:
        return finish_blocked(
            exception_error,
            f"{exception_error}: {exception_error}",
            "obtain a fully covering, current operator missing-price exception",
        )
    if hard_blockers:
        rendered = ", ".join(f"{name}={value}" for name, value in sorted(hard_blockers.items()))
        return finish_blocked(
            REASON_NON_TOLERABLE_BLOCKERS,
            f"non-tolerable blockers: {rendered}",
            "resolve the technical blockers and rerun finalize",
        )
    if not proven:
        return finish_blocked(
            REASON_UNACCOUNTED_INPUT_ROWS_UNPROVEN,
            "input scope is not proven: snapshot evidence lacks a matching saas_count",
            "freeze a snapshot whose source count equals its row count; do not publish",
        )
    if int(unrecorded_business_skips) > 0:
        return finish_blocked(
            REASON_UNRECORDED_BUSINESS_SKIP,
            f"unrecorded_business_skip_rows={int(unrecorded_business_skips)}",
            "record reason_code+record_id for every business-skip row",
        )

    if normalized["remote_incomplete"] > limits["max_remote_incomplete"]:
        return finish_blocked(
            REASON_REMOTE_INCOMPLETE_LIMIT_EXCEEDED,
            f"remote_incomplete={normalized['remote_incomplete']} > "
            f"max_remote_incomplete={limits['max_remote_incomplete']}",
            "wait for remote jobs to finish; remote gaps cannot be excused",
        )
    if normalized["unresolved_remote_tasks"] > limits["max_unresolved_remote_tasks"]:
        return finish_blocked(
            REASON_UNRESOLVED_REMOTE_TASKS_LIMIT_EXCEEDED,
            f"unresolved_remote_tasks={normalized['unresolved_remote_tasks']} > "
            f"max_unresolved_remote_tasks={limits['max_unresolved_remote_tasks']}",
            "reconcile unresolved remote tasks; they cannot be excused",
        )
    if normalized["unaccounted_input_rows"] > limits["max_unaccounted_input_rows"]:
        return finish_blocked(
            REASON_UNACCOUNTED_INPUT_ROWS_LIMIT_EXCEEDED,
            f"unaccounted_input_rows={normalized['unaccounted_input_rows']} > "
            f"max_unaccounted_input_rows={limits['max_unaccounted_input_rows']}",
            "investigate the lost source/output rows; they cannot be excused",
        )
    # Even inside a legacy max_* allowance, a non-zero remote/unaccounted count
    # can never be COMPLETE (the hard condition is all four == 0) and can never
    # be a business exception.
    if normalized["remote_incomplete"] > 0:
        return finish_blocked(
            REASON_REMOTE_INCOMPLETE_NOT_ZERO,
            f"remote_incomplete={normalized['remote_incomplete']} must be 0 for a "
            f"COMPLETE publication (max_remote_incomplete={limits['max_remote_incomplete']}); "
            "remote gaps cannot be excused",
            "wait for the remote jobs to settle; remote gaps are never excusable",
        )
    if normalized["unresolved_remote_tasks"] > 0:
        return finish_blocked(
            REASON_UNRESOLVED_REMOTE_TASKS_NOT_ZERO,
            f"unresolved_remote_tasks={normalized['unresolved_remote_tasks']} must be 0 "
            "for a COMPLETE publication; unresolved remote tasks cannot be excused",
            "reconcile every unresolved remote task; they are never excusable",
        )
    if normalized["unaccounted_input_rows"] > 0:
        return finish_blocked(
            REASON_UNACCOUNTED_INPUT_ROWS_NOT_ZERO,
            f"unaccounted_input_rows={normalized['unaccounted_input_rows']} must be 0 "
            "for a COMPLETE publication; unaccounted rows cannot be excused",
            "investigate the lost source/output rows; they are never excusable",
        )

    missing = normalized["missing_price_rows"]
    if missing == 0:
        if exception is not None:
            return finish_blocked(
                REASON_EXCEPTION_PROVIDED_WITHOUT_MISSING,
                "a missing-price exception was supplied but missing_price_rows=0",
                "remove the unnecessary exception; run without it",
            )
        if not publication:
            return CompletenessDecision(
                state=STATE_ACTIVE,
                reason_code=None,
                counts=normalized,
                thresholds=limits,
                blocker_text="none; publication pending",
                next_action="materialize the final workbook from the frozen snapshot",
                input_scope=scope,
                business_skips=skip_manifest,
                unrecorded_business_skips=int(unrecorded_business_skips),
                enforced=integrity_enforced(),
                mode=integrity_mode(),
            )
        return CompletenessDecision(
            state=STATE_COMPLETE,
            reason_code=None,
            counts=normalized,
            thresholds=limits,
            blocker_text="none",
            next_action="none; formal Excel is materialized",
            input_scope=scope,
            business_skips=skip_manifest,
            unrecorded_business_skips=int(unrecorded_business_skips),
            enforced=integrity_enforced(),
            mode=integrity_mode(),
        )

    # missing > 0: only a fully validated, exactly covering operator exception
    # may turn this into CWX; thresholds never legalise a gap.
    if exception is None:
        return finish_blocked(
            REASON_MISSING_PRICE_THRESHOLD_EXCEEDED,
            f"missing_price_rows={missing} > max_missing_price_rows="
            f"{limits['max_missing_price_rows']} and no approved missing-price exception",
            "obtain a business-approved missing-price exception file, or complete the crawl",
        )
    digest = exception.digest()
    return CompletenessDecision(
        state=STATE_COMPLETE_WITH_EXCEPTIONS,
        reason_code=None,
        counts=normalized,
        thresholds=limits,
        blocker_text=(
            f"accepted_missing_price_exceptions={len(exception.records)}; "
            f"exception_id=sha256:{exception.manifest_sha256[:16]}; "
            f"approved_by={exception.approved_by}; approved_at={exception.approved_at}; "
            "remote_incomplete=0; unresolved_remote_tasks=0; unaccounted_input_rows=0"
        ),
        next_action="none; published with approved missing-price exceptions",
        exception_digest=digest,
        input_scope=scope,
        business_skips=skip_manifest,
        unrecorded_business_skips=int(unrecorded_business_skips),
        enforced=integrity_enforced(),
        mode=integrity_mode(),
    )


def should_block_publication(decision: CompletenessDecision) -> bool:
    """True when the caller must refuse to publish in the current mode.

    In ``enforce`` mode every BLOCKED decision blocks.  In ``observe`` mode the
    caller is allowed to continue only for completeness-only failures (the
    decision still records ``state=BLOCKED`` + ``enforced=False``); the caller
    must have already handled hard evidence errors itself.
    """
    if not decision.blocked:
        return False
    return decision.enforced


# ---------------------------------------------------------------------------
# durable metrics helpers
# ---------------------------------------------------------------------------
#
# Compatibility path (labelled): already-persisted ``metrics_json.completeness``
# blocks are decoded through ``decision_from_metrics``.  A block that does not
# prove the four counts is downgraded to an explicit BLOCKED
# ``COMPLETENESS_COUNTS_UNPROVEN`` decision -- this is a *read-only* downgrade:
# it never rewrites durable data, never raises (status/dashboard projections
# must stay available for old batches) and never yields COMPLETE.  Only a block
# carrying exactly the four non-negative integer counts keeps its recorded
# state.


def _safe_optional_int(value: Any) -> int | None:
    """Best-effort int coercion for read-only durable evidence; never raises."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    parsed = _safe_optional_int(value)
    return default if parsed is None or parsed < 0 else parsed


def _safe_thresholds(block: Mapping[str, Any]) -> dict[str, int]:
    """Decode persisted thresholds; corrupted values fall back to defaults."""
    raw = block.get("thresholds")
    try:
        return CompletenessThresholds.from_mapping(
            raw if isinstance(raw, Mapping) else None
        ).as_dict()
    except (TypeError, ValueError):
        return CompletenessThresholds().as_dict()


def _safe_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _safe_skip_manifest(value: Any) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(dict(item) for item in value if isinstance(item, Mapping))


def _unproven_durable_decision(
    block: Mapping[str, Any], error: CountsUnprovenError
) -> CompletenessDecision:
    """Decode an already-persisted block whose counts are not proven."""
    recorded_state = str(block.get("state") or "").strip()
    return CompletenessDecision(
        state=STATE_BLOCKED,
        reason_code=REASON_COMPLETENESS_COUNTS_UNPROVEN,
        counts={},
        thresholds=_safe_thresholds(block),
        blocker_text=(
            f"durable completeness block recorded state={recorded_state or 'unknown'} "
            f"but its counts are unproven: {error}"
        ),
        next_action=(
            "treat this publication as unverified; re-finalize from a frozen "
            "snapshot with proven counts if a COMPLETE record is required"
        ),
        input_scope=_safe_mapping(block.get("input_scope")),
        business_skips=_safe_skip_manifest(block.get("business_skips")),
        unrecorded_business_skips=_safe_nonneg_int(
            block.get("unrecorded_business_skip_rows")
        ),
        # Unproven evidence is a contract violation, not a tolerable operational
        # gap: it blocks even if the decision is read while mode=observe.
        enforced=True,
        mode=str(block.get("mode") or MODE_ENFORCE),
        schema_version=(
            _safe_optional_int(block.get("schema_version")) or SCHEMA_VERSION
        ),
        basis=str(block.get("basis") or "frozen_publication"),
        counts_snapshot_id=_safe_optional_int(block.get("counts_snapshot_id")),
        counts_observed_at=(
            str(block["counts_observed_at"]) if block.get("counts_observed_at") else None
        ),
    )


def decision_from_metrics(metrics: Mapping[str, Any] | None) -> CompletenessDecision | None:
    """Parse a durable ``metrics_json.completeness`` block, if present.

    The recorded state is honoured only when the four counts are proven; an
    unproven payload is downgraded to BLOCKED/COMPLETENESS_COUNTS_UNPROVEN (see
    the compatibility-path note above) and can never decode as COMPLETE.
    """
    if not isinstance(metrics, Mapping):
        return None
    block = metrics.get("completeness")
    if not isinstance(block, Mapping):
        return None
    state = str(block.get("state") or "").strip()
    if state not in {
        STATE_COMPLETE,
        STATE_COMPLETE_WITH_EXCEPTIONS,
        STATE_BLOCKED,
        STATE_WAITING_USER,
        STATE_ACTIVE,
        STATE_COMPLETE_LEGACY_UNVERIFIED,
    }:
        return None
    try:
        counts = normalize_counts(block.get("counts"))
    except CountsUnprovenError as exc:
        return _unproven_durable_decision(block, exc)
    return CompletenessDecision(
        state=state,
        reason_code=(
            str(block.get("reason_code")) if block.get("reason_code") is not None else None
        ),
        counts=counts,
        thresholds=_safe_thresholds(block),
        blocker_text=str(block.get("blocker") or ""),
        next_action=str(block.get("next_action") or ""),
        exception_digest=(
            _safe_mapping(block.get("exception"))
            if isinstance(block.get("exception"), Mapping)
            else None
        ),
        input_scope=_safe_mapping(block.get("input_scope")),
        business_skips=_safe_skip_manifest(block.get("business_skips")),
        unrecorded_business_skips=_safe_nonneg_int(
            block.get("unrecorded_business_skip_rows")
        ),
        enforced=bool(block.get("enforced", True)),
        mode=str(block.get("mode") or MODE_ENFORCE),
        schema_version=(
            _safe_optional_int(block.get("schema_version")) or SCHEMA_VERSION
        ),
        basis=str(block.get("basis") or "frozen_publication"),
        counts_snapshot_id=_safe_optional_int(block.get("counts_snapshot_id")),
        counts_observed_at=(
            str(block["counts_observed_at"]) if block.get("counts_observed_at") else None
        ),
    )


def legacy_decision() -> CompletenessDecision:
    """Decision for a historical FINALIZED batch without completeness evidence.

    The zero counts here are display placeholders for a batch that never had
    completeness evidence (``basis="legacy_metrics"``, blocker says the counts
    are not proven); the state is ``COMPLETE_LEGACY_UNVERIFIED`` and is never
    counted as COMPLETE.
    """
    return CompletenessDecision(
        state=STATE_COMPLETE_LEGACY_UNVERIFIED,
        reason_code=REASON_LEGACY_UNVERIFIED,
        counts={key: 0 for key in COUNT_KEYS},
        thresholds=CompletenessThresholds().as_dict(),
        blocker_text="legacy final without completeness evidence; counts not proven",
        next_action=(
            "none; published before completeness evidence existed; treat as unverified "
            "and do not count as COMPLETE"
        ),
        enforced=False,
        mode=integrity_mode(),
        basis="legacy_metrics",
    )


def assess_already_finalized(metrics: Mapping[str, Any] | None) -> CompletenessDecision:
    """Durable-state reuse for the ALREADY_FINALIZED / recovering paths.

    NEVER recomputes counts from live state; the durable publication is the only
    authority (spec §4.5/I-7).  A block whose counts are unproven is downgraded
    to BLOCKED/``COMPLETENESS_COUNTS_UNPROVEN`` (never COMPLETE); a batch with no
    completeness block at all stays ``COMPLETE_LEGACY_UNVERIFIED``.
    """
    decision = decision_from_metrics(metrics)
    if decision is None:
        return legacy_decision()
    return decision


def completeness_metrics(
    decision: CompletenessDecision,
    *,
    frozen_snapshot_id: int | None,
    observed_at: str | None = None,
) -> dict[str, Any]:
    """Build the additive metrics fragment persisted with the publication."""
    block = decision.as_completeness_block()
    if frozen_snapshot_id is not None:
        block["frozen_snapshot_id"] = int(frozen_snapshot_id)
        block["counts_snapshot_id"] = int(frozen_snapshot_id)
    if observed_at:
        block["counts_observed_at"] = observed_at
    fragment: dict[str, Any] = {"completeness": block}
    fragment.update(decision.as_flat_metrics())
    return fragment


def validate_durable_completeness(metrics: Mapping[str, Any]) -> None:
    """Store-level anti-bypass invariant (see daily_audit_store).

    A durable COMPLETE block may never carry a non-zero count; a CWX block must
    carry a complete exception digest; a completeness block must prove all four
    counts as non-negative integers (an unproven block is rejected here: this
    runs on the publication/write path, where fabrication is never acceptable).
    Read-only projections never call this; they downgrade via
    :func:`decision_from_metrics` instead.  Raises ``ValueError`` when the
    invariants are violated.
    """
    decision = decision_from_metrics(metrics)
    if decision is None:
        return
    if decision.reason_code == REASON_COMPLETENESS_COUNTS_UNPROVEN:
        raise ValueError(
            "durable completeness block does not prove the four frozen counts"
        )
    if decision.state == STATE_COMPLETE:
        if any(int(value) != 0 for value in decision.counts.values()):
            raise ValueError("COMPLETE requires zero completeness counters")
        if decision.exception_digest is not None:
            raise ValueError("COMPLETE must not carry a missing-price exception")
    if decision.state == STATE_COMPLETE_WITH_EXCEPTIONS:
        if int(decision.counts.get("missing_price_rows", 0)) <= 0:
            raise ValueError(
                "COMPLETE_WITH_EXCEPTIONS requires a positive missing_price_rows count"
            )
        for key in ("remote_incomplete", "unresolved_remote_tasks", "unaccounted_input_rows"):
            if int(decision.counts.get(key, 0)) != 0:
                raise ValueError(
                    f"COMPLETE_WITH_EXCEPTIONS cannot excuse {key}"
                )
        if not decision.exception_digest:
            raise ValueError("COMPLETE_WITH_EXCEPTIONS requires an exception digest")


def assert_counts_snapshot_binding(
    metrics: Mapping[str, Any], *, frozen_snapshot_id: int | None
) -> None:
    """FINALIZED completeness must be bound to the frozen snapshot."""
    block = metrics.get("completeness") if isinstance(metrics, Mapping) else None
    if not isinstance(block, Mapping):
        return
    if frozen_snapshot_id is None:
        return
    bound = block.get("counts_snapshot_id")
    if bound is None:
        raise ValueError("completeness.counts_snapshot_id is required for FINALIZED metrics")
    if int(bound) != int(frozen_snapshot_id):
        raise ValueError("completeness counts are not bound to the frozen snapshot")
