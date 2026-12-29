"""Shared, side-effect-free workbook identity gate (CNNC v1.3 P0/C1/C2).

The legacy approval tools select rows from ``record_results`` by cell colour.
They cannot be made safe for a new layout that still contains that sheet.  New
artifacts therefore use distinct layouts and an in-workbook identity marker;
this module is the single read-only classifier used before any cURL/credential
access.  The marker is embedded in the XLSX (not in a sidecar), so Save As,
renaming and deleting adjacent files cannot downgrade an artifact.

No function here writes to a workbook unless the explicit ``bind_*`` helper is
called by a producer.  Classification never evaluates formulas and never reads
external links.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from openpyxl import load_workbook


IDENTITY_SHEET = "_cnnc_file_identity"
LEGACY_SHEET = "record_results"
SNAPSHOT_SHEET = "当前结果"
FORMAL_V2_SHEET = "record_results_v2"

KIND_LEGACY_FINAL = "legacy_final"
KIND_LEGACY_REVIEW = "legacy_review"
KIND_PROGRESS_SNAPSHOT = "progress_snapshot"
KIND_FORMAL_FINAL_V2 = "formal_final_v2"

SNAPSHOT_SCHEMA_VERSION = "cnnc.progress_snapshot.v1"
SNAPSHOT_DISPLAY_VERSION = "progress_snapshot_v1"
FORMAL_V2_SCHEMA_VERSION = "cnnc.formal_final_v2.1"
FORMAL_V2_DISPLAY_VERSION = "formal_final_v2"
APPROVAL_POLICY_FORBIDDEN = "forbidden"

_NEW_LAYOUTS = {
    KIND_PROGRESS_SNAPSHOT: {
        "sheet": SNAPSHOT_SHEET,
        "schema": SNAPSHOT_SCHEMA_VERSION,
        "display": SNAPSHOT_DISPLAY_VERSION,
    },
    KIND_FORMAL_FINAL_V2: {
        "sheet": FORMAL_V2_SHEET,
        "schema": FORMAL_V2_SCHEMA_VERSION,
        "display": FORMAL_V2_DISPLAY_VERSION,
    },
}
_REQUIRED_MARKER_KEYS = (
    "identity_kind",
    "schema_version",
    "display_version",
    "approval_policy",
)
_REQUIRED_RESULT_HEADERS = frozenset(
    {"SaaS商品ID", "SKU编号", "互联网标题", "模型审核结果"}
)
_ALL_LAYOUT_SHEETS = frozenset({LEGACY_SHEET, SNAPSHOT_SHEET, FORMAL_V2_SHEET})


class WorkbookIdentityError(ValueError):
    """Stable, non-secret reason a workbook cannot be trusted for an action."""

    def __init__(self, code: str, message: str) -> None:
        self.code = str(code)
        super().__init__(f"{self.code}: {message}")


@dataclass(frozen=True)
class WorkbookIdentity:
    kind: str
    layout_sheet: str
    schema_version: str
    display_version: str
    approval_allowed: bool
    evidence: str
    marker: Mapping[str, str]


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _sheet_names(workbook: Any) -> tuple[str, ...]:
    return tuple(str(name) for name in workbook.sheetnames)


def _read_marker(workbook: Any) -> dict[str, str]:
    if IDENTITY_SHEET not in _sheet_names(workbook):
        raise WorkbookIdentityError(
            "IDENTITY_MARKER_MISSING",
            "new-format workbook is missing its embedded identity marker",
        )
    sheet = workbook[IDENTITY_SHEET]
    values: dict[str, str] = {}
    # Marker is a tiny key/value table.  Never use formulas or rich content.
    for row_index in range(1, min(int(sheet.max_row), 100) + 1):
        key_cell = sheet.cell(row_index, 1)
        value_cell = sheet.cell(row_index, 2)
        key = _text(key_cell.value)
        if not key:
            continue
        if getattr(key_cell, "data_type", "") == "f" or getattr(value_cell, "data_type", "") == "f":
            raise WorkbookIdentityError(
                "IDENTITY_MARKER_INVALID", "identity marker must contain literal values"
            )
        if key in values:
            raise WorkbookIdentityError(
                "IDENTITY_MARKER_DUPLICATE", "identity marker contains a duplicate key"
            )
        values[key] = _text(value_cell.value)
    for key in _REQUIRED_MARKER_KEYS:
        if not values.get(key):
            raise WorkbookIdentityError(
                "IDENTITY_MARKER_INCOMPLETE", f"identity marker is missing {key}"
            )
    return values


def _check_result_headers(workbook: Any, sheet_name: str) -> None:
    sheet = workbook[sheet_name]
    if int(sheet.max_row) < 1 or int(sheet.max_column) < 1:
        raise WorkbookIdentityError(
            "RESULT_HEADERS_MISSING", f"{sheet_name} has no header row"
        )
    headers = {
        _text(sheet.cell(1, column).value)
        for column in range(1, int(sheet.max_column) + 1)
    }
    missing = sorted(_REQUIRED_RESULT_HEADERS - headers)
    if missing:
        raise WorkbookIdentityError(
            "RESULT_HEADERS_INVALID",
            f"{sheet_name} is missing required headers: {','.join(missing)}",
        )


def _classify_loaded(workbook: Any) -> WorkbookIdentity:
    names = _sheet_names(workbook)
    name_set = set(names)
    present_layouts = name_set & _ALL_LAYOUT_SHEETS

    if IDENTITY_SHEET in name_set:
        marker = _read_marker(workbook)
        kind = marker["identity_kind"]
        spec = _NEW_LAYOUTS.get(kind)
        if spec is None:
            raise WorkbookIdentityError(
                "IDENTITY_KIND_UNKNOWN", "embedded identity kind is not supported"
            )
        if marker["schema_version"] != spec["schema"]:
            raise WorkbookIdentityError(
                "IDENTITY_SCHEMA_CONFLICT",
                "embedded schema_version does not match the declared file kind",
            )
        if marker["display_version"] != spec["display"]:
            raise WorkbookIdentityError(
                "DISPLAY_VERSION_CONFLICT",
                "embedded display_version does not match the declared file kind",
            )
        if marker["approval_policy"] != APPROVAL_POLICY_FORBIDDEN:
            raise WorkbookIdentityError(
                "APPROVAL_POLICY_UNTRUSTED",
                "new-format artifacts must explicitly forbid legacy approval",
            )
        expected_sheet = spec["sheet"]
        if expected_sheet not in name_set:
            raise WorkbookIdentityError(
                "LAYOUT_MARKER_CONFLICT",
                f"{kind} requires the {expected_sheet} worksheet",
            )
        # A new file may never carry any other result/snapshot layout.  In
        # particular formal_final_v2 and progress_snapshot never carry
        # record_results, not even as a compatibility copy.
        mixed = sorted(present_layouts - {expected_sheet})
        if mixed:
            raise WorkbookIdentityError(
                "MIXED_IDENTITY_LAYOUT",
                "new-format workbook contains conflicting layout worksheets: "
                + ",".join(mixed),
            )
        _check_result_headers(workbook, expected_sheet)
        return WorkbookIdentity(
            kind=kind,
            layout_sheet=expected_sheet,
            schema_version=spec["schema"],
            display_version=spec["display"],
            approval_allowed=False,
            evidence="embedded_marker",
            marker=dict(marker),
        )

    if SNAPSHOT_SHEET in name_set or FORMAL_V2_SHEET in name_set:
        raise WorkbookIdentityError(
            "IDENTITY_MARKER_MISSING",
            "new-format layout is present without its embedded identity marker",
        )
    if LEGACY_SHEET not in name_set:
        raise WorkbookIdentityError(
            "IDENTITY_UNKNOWN",
            "workbook has no supported CNNC audit result layout",
        )
    _check_result_headers(workbook, LEGACY_SHEET)
    # The review writer shares the old result sheet. Its metadata, review
    # columns and summary label survive independently in saved copies.
    description = str(workbook.properties.description or "")
    columns = {_text(cell.value) for cell in workbook[LEGACY_SHEET][1]}
    review = ("incremental_audit_review_snapshot_id=" in description
              or {"结果状态", "价格结果", "是否需要人工确认"} <= columns
              or ("summary" in names and any(
                  _text(row[0]) == "复核表 frozen snapshot"
                  for row in workbook["summary"].iter_rows(max_col=1, values_only=True))))
    if review:
        # The frozen review writer historically shared record_results.  The
        # production reference's reject loader must never select rows from it:
        # a renamed copy with a bright-yellow F cell would otherwise look like
        # an old final reject candidate.  Its legacy approve path (non-red/
        # non-yellow, current-pending candidates) predates this gate and stays
        # available unchanged; this module grants no new approval eligibility.
        return WorkbookIdentity(
            kind=KIND_LEGACY_REVIEW,
            layout_sheet=LEGACY_SHEET,
            schema_version="legacy-review-unmarked",
            display_version="legacy_review",
            approval_allowed=True,
            evidence="review_marker",
            marker={},
        )
    return WorkbookIdentity(
        kind=KIND_LEGACY_FINAL,
        layout_sheet=LEGACY_SHEET,
        schema_version="legacy-unmarked",
        display_version="legacy",
        approval_allowed=True,
        evidence="legacy_layout",
        marker={},
    )


def inspect_audit_workbook(source: Any) -> WorkbookIdentity:
    """Classify a path or an already loaded openpyxl workbook.

    Malformed archives, non-XLSX files and marker conflicts raise
    :class:`WorkbookIdentityError` (a ``ValueError`` subclass).  A path is
    opened read-only in the sense that it is never saved or modified.
    """

    if isinstance(source, (str, Path)):
        path = Path(source)
        if path.suffix.lower() not in {".xlsx", ".xlsm"}:
            raise WorkbookIdentityError(
                "IDENTITY_UNKNOWN", "workbook path must end in .xlsx or .xlsm"
            )
        try:
            workbook = load_workbook(path, read_only=False, data_only=False)
        except Exception as exc:  # noqa: BLE001 - any corrupt archive is untrusted
            raise WorkbookIdentityError(
                "WORKBOOK_UNREADABLE", "workbook is missing or cannot be parsed"
            ) from exc
        try:
            return _classify_loaded(workbook)
        finally:
            workbook.close()
    try:
        return _classify_loaded(source)
    except WorkbookIdentityError:
        raise
    except Exception as exc:  # noqa: BLE001 - malformed in-memory workbook
        raise WorkbookIdentityError(
            "WORKBOOK_UNREADABLE", "workbook object cannot be classified"
        ) from exc


def require_legacy_action_workbook(source: Any, action: str) -> WorkbookIdentity:
    """Gate both legacy approval actions before any credential/network path.

    Only the historical ``record_results`` layout is accepted.  A workbook
    carrying the frozen-review metadata is refused for reject but keeps the
    reference version's existing legacy approve rule (no new eligibility is
    granted here).  Snapshots and ``formal_final_v2`` are forbidden for both
    approve and reject; a future approval policy decision must be made
    explicitly rather than inherited by accidentally treating a display
    version as a legacy selection rule.
    """

    if action not in {"approve", "reject"}:
        raise ValueError("action must be approve or reject")
    identity = inspect_audit_workbook(source)
    if identity.kind == KIND_LEGACY_REVIEW:
        if action == "approve" and identity.approval_allowed:
            return identity
        raise WorkbookIdentityError(
            "REVIEW_NOT_FINAL",
            "复核表不能作为旧版驳回候选来源",
        )
    if identity.kind != KIND_LEGACY_FINAL or not identity.approval_allowed:
        raise WorkbookIdentityError(
            "NEW_FORMAT_APPROVAL_FORBIDDEN",
            f"{identity.kind} is not authorized for legacy {action}",
        )
    return identity


def bind_workbook_identity(
    workbook: Any,
    kind: str,
    *,
    business_date: str = "",
    source_snapshot_id: str = "",
    export_id: str = "",
    producer_version: str = "cnnc-file-identity-v1",
) -> WorkbookIdentity:
    """Embed a non-secret identity marker in a producer-created workbook.

    The caller must already have created the exact new layout sheet.  This
    helper deliberately refuses to add a marker to legacy ``record_results``.
    It never adds a second layout sheet or a sidecar.
    """

    spec = _NEW_LAYOUTS.get(kind)
    if spec is None:
        raise WorkbookIdentityError(
            "IDENTITY_KIND_UNKNOWN", "only new-format artifacts can be bound"
        )
    names = set(_sheet_names(workbook))
    if IDENTITY_SHEET in names:
        raise WorkbookIdentityError(
            "IDENTITY_MARKER_DUPLICATE", "workbook already has an identity marker"
        )
    if spec["sheet"] not in names:
        raise WorkbookIdentityError(
            "LAYOUT_MARKER_CONFLICT", f"{kind} requires the {spec['sheet']} worksheet"
        )
    forbidden = sorted((names & _ALL_LAYOUT_SHEETS) - {spec["sheet"]})
    if forbidden:
        raise WorkbookIdentityError(
            "MIXED_IDENTITY_LAYOUT",
            "refusing to bind mixed layouts: " + ",".join(forbidden),
        )
    _check_result_headers(workbook, spec["sheet"])

    marker = workbook.create_sheet(IDENTITY_SHEET)
    marker.sheet_state = "veryHidden"
    marker.append(["key", "value"])
    rows = [
        ("identity_kind", kind),
        ("schema_version", spec["schema"]),
        ("display_version", spec["display"]),
        ("approval_policy", APPROVAL_POLICY_FORBIDDEN),
        ("producer_version", producer_version),
    ]
    for optional_key, optional_value in (
        ("business_date", business_date),
        ("source_snapshot_id", source_snapshot_id),
        ("export_id", export_id),
    ):
        if _text(optional_value):
            rows.append((optional_key, _text(optional_value)))
    for key, value in rows:
        marker.append([key, value])
    return _classify_loaded(workbook)


__all__ = [
    "APPROVAL_POLICY_FORBIDDEN",
    "FORMAL_V2_DISPLAY_VERSION",
    "FORMAL_V2_SCHEMA_VERSION",
    "FORMAL_V2_SHEET",
    "IDENTITY_SHEET",
    "KIND_FORMAL_FINAL_V2",
    "KIND_LEGACY_FINAL",
    "KIND_LEGACY_REVIEW",
    "KIND_PROGRESS_SNAPSHOT",
    "LEGACY_SHEET",
    "SNAPSHOT_DISPLAY_VERSION",
    "SNAPSHOT_SCHEMA_VERSION",
    "SNAPSHOT_SHEET",
    "WorkbookIdentity",
    "WorkbookIdentityError",
    "bind_workbook_identity",
    "inspect_audit_workbook",
    "require_legacy_action_workbook",
]
