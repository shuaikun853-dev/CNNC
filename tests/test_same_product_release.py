"""Release-gate tests: shipped policy config, final-table marking, rollback edges.

The final table is the artifact operators act on.  The model ``NOT_SAME``
marking must be visible but must never move the controlled approval boundary:
``scripts/reject_saas_audit_excel.py`` and ``scripts/approve_saas_audit_excel.py``
read the 互联网标题 (F column) fill colour, and FFC7CE/FFFF00 are reserved for
that decision.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import load_workbook

from app.schemas.workflow import SaasSameProductApprovalAuditResponse, SaasSameProductApprovalAuditResult, WorkflowAction
from app.services.daily_audit_store import DailyAuditStore
from app.services.same_product_match_policy import (
    MAX_ATTEMPTS,
    MAX_CONCURRENCY,
    MAX_ELAPSED_SECONDS,
    MAX_REQUEST_TIMEOUT_SECONDS,
    NotSameHighlight,
    RESERVED_APPROVAL_FILL_COLORS,
    load_same_product_policy,
)
from scripts.audit_saas_excel_file import (
    NOT_SAME_HIGHLIGHT_COLUMNS,
    _not_same_highlight_fill,
    write_audit_workbook,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = REPO_ROOT / "config" / "same_product_match.json"
RELEASE_BUSINESS_DATE = "2026-11-24"


# ---------------------------------------------------------------------------
# Shipped policy config
# ---------------------------------------------------------------------------
def test_shipped_config_exists_and_uses_the_release_schema() -> None:
    assert CONFIG_PATH.is_file(), "the release config must be tracked, not generated at runtime"
    document = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    assert document["schema_version"] == 1
    assert document["policy_version"] == "attributes_binary_v1"
    assert document["enabled"] is True
    assert document["effective_business_date"] == RELEASE_BUSINESS_DATE


def test_shipped_config_stays_inside_the_frozen_bounds() -> None:
    policy = load_same_product_policy(REPO_ROOT, RELEASE_BUSINESS_DATE)
    assert policy.is_binary and policy.selected
    assert policy.batch_size == 1
    assert 1 <= policy.max_concurrency <= MAX_CONCURRENCY
    assert 1 <= policy.max_attempts <= MAX_ATTEMPTS
    assert 0 < policy.request_timeout_seconds <= MAX_REQUEST_TIMEOUT_SECONDS
    assert 0 < policy.max_elapsed_seconds <= MAX_ELAPSED_SECONDS
    # The day before the effective date must stay legacy, byte for byte.
    assert not load_same_product_policy(REPO_ROOT, "2026-11-23").selected


def test_shipped_config_never_reuses_the_approval_boundary_colours() -> None:
    policy = load_same_product_policy(REPO_ROOT, RELEASE_BUSINESS_DATE)
    assert policy.not_same_fill_color not in RESERVED_APPROVAL_FILL_COLORS
    assert policy.not_same_highlight is not None
    assert policy.not_same_highlight.scope == "cell"


def test_reserved_colours_match_the_controlled_approval_scripts() -> None:
    from scripts.approve_saas_audit_excel import EXCLUDED_FILL_COLORS
    from scripts.reject_saas_audit_excel import REJECT_FILL_COLORS

    assert RESERVED_APPROVAL_FILL_COLORS == set(REJECT_FILL_COLORS)
    assert RESERVED_APPROVAL_FILL_COLORS == set(EXCLUDED_FILL_COLORS)


def test_reserved_fill_is_refused_at_render_time() -> None:
    for colour in sorted(RESERVED_APPROVAL_FILL_COLORS):
        with pytest.raises(ValueError):
            _not_same_highlight_fill(NotSameHighlight(fill_color=colour[2:]))


# ---------------------------------------------------------------------------
# Final close-out table marking
# ---------------------------------------------------------------------------
HEADERS = ["vCommodityId", "queryStr", "skuName", "extLink"]


def _result(match: str, action: WorkflowAction = WorkflowAction.MANUAL_CHECK) -> SaasSameProductApprovalAuditResult:
    return SaasSameProductApprovalAuditResult(
        vCommodityId="v1",
        skuId="sku1",
        queryStr="中核标题",
        skuName="互联网标题",
        title_match_result=match,
        title_match_confidence=0.0,
        primary_action=action,
    )


def _write(tmp_path: Path, matches: list[str], **kwargs) -> Path:
    rows = [
        {"vCommodityId": f"v{index}", "queryStr": "中核标题", "skuName": "互联网标题", "extLink": f"https://x/{index}"}
        for index in range(len(matches))
    ]
    enriched = [{"customerPriceStatus": "FOUND", "customerPrice": 1} for _ in matches]
    response = SaasSameProductApprovalAuditResponse(
        total_records=len(rows),
        summary={},
        record_results=[_result(match) for match in matches],
    )
    path = tmp_path / "final.xlsx"
    write_audit_workbook(path, list(HEADERS), rows, enriched, response, **kwargs)
    return path


def _row_fills(path: Path) -> list[dict[str, str]]:
    def argb(cell) -> str:
        colour = str(cell.fill.fgColor.rgb or "")
        # openpyxl renders 6-hex colours as 00RRGGBB and 8-hex as FFRRGGBB.
        return f"FF{colour[2:]}" if len(colour) == 8 else colour

    workbook = load_workbook(path)
    try:
        sheet = workbook["record_results"]
        header = [cell.value for cell in sheet[1]]
        fills = []
        for row in sheet.iter_rows(min_row=2, values_only=False):
            fills.append(
                {
                    str(header[index]): argb(cell)
                    for index, cell in enumerate(row)
                    if header[index]
                }
            )
        return fills
    finally:
        workbook.close()


def test_not_same_rows_are_marked_yellow_in_the_final_table(tmp_path: Path) -> None:
    policy = load_same_product_policy(REPO_ROOT, RELEASE_BUSINESS_DATE)
    path = _write(tmp_path, ["SAME", "NOT_SAME"], not_same_highlight=policy.not_same_highlight)
    fills = _row_fills(path)
    expected = f"FF{policy.not_same_fill_color}"
    # Only the verdict and its reason are marked; the F column (互联网标题) and
    # every other column keep their original fill.
    assert fills[1]["标题匹配结果"] == expected
    assert fills[1]["互联网标题"] != expected
    assert fills[1]["SaaS商品ID"] != expected
    assert fills[0]["标题匹配结果"] != expected


def test_marking_never_uses_a_reserved_approval_colour(tmp_path: Path) -> None:
    policy = load_same_product_policy(REPO_ROOT, RELEASE_BUSINESS_DATE)
    path = _write(tmp_path, ["NOT_SAME"], not_same_highlight=policy.not_same_highlight)
    fills = _row_fills(path)[0]
    assert fills["互联网标题"] not in RESERVED_APPROVAL_FILL_COLORS


def test_cell_scope_marks_only_the_verdict_columns(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        ["NOT_SAME"],
        not_same_highlight=NotSameHighlight(fill_color="FFEB9C", scope="cell"),
    )
    fills = _row_fills(path)[0]
    assert fills["标题匹配结果"] == "FFFFEB9C"
    assert fills["互联网标题"] != "FFFFEB9C"
    assert set(NOT_SAME_HIGHLIGHT_COLUMNS) == {"title_match_result", "title_match_reason"}


def test_legacy_run_has_no_marking(tmp_path: Path) -> None:
    legacy = load_same_product_policy(REPO_ROOT, "2026-11-23")
    assert legacy.not_same_highlight is None
    path = _write(tmp_path, ["NOT_SAME"], not_same_highlight=legacy.not_same_highlight)
    fills = _row_fills(path)[0]
    assert fills["互联网标题"] not in RESERVED_APPROVAL_FILL_COLORS
    assert fills["标题匹配结果"] != "FFFFEB9C"


def test_marking_does_not_override_a_blocked_or_over_30_row(tmp_path: Path) -> None:
    """Price-index block (red) and >30% (red) keep their colour."""
    policy = load_same_product_policy(REPO_ROOT, RELEASE_BUSINESS_DATE)
    rows = [{"vCommodityId": "v1", "queryStr": "中核标题", "skuName": "互联网标题", "extLink": "https://x/1"}]
    enriched = [{"customerPriceStatus": "FOUND", "customerPrice": 100}]
    response = SaasSameProductApprovalAuditResponse(
        total_records=1, summary={}, record_results=[_result("NOT_SAME")]
    )
    path = tmp_path / "over.xlsx"
    rows[0]["price"] = 200  # SaaS price > customer price
    write_audit_workbook(
        path, list(HEADERS), rows, enriched, response, not_same_highlight=policy.not_same_highlight
    )
    fills = _row_fills(path)[0]
    assert fills["互联网标题"] == "FFFFC7CE"
    assert fills["SaaS商品ID"] == "FFFFC7CE"


def test_marking_is_idempotent_across_rewrites(tmp_path: Path) -> None:
    policy = load_same_product_policy(REPO_ROOT, RELEASE_BUSINESS_DATE)
    first = _write(tmp_path / "a", ["NOT_SAME"], not_same_highlight=policy.not_same_highlight)
    second = _write(tmp_path / "b", ["NOT_SAME"], not_same_highlight=policy.not_same_highlight)
    assert _row_fills(first) == _row_fills(second)


# ---------------------------------------------------------------------------
# Rollback boundary of the deployment itself
# ---------------------------------------------------------------------------
def test_policy_loader_never_writes_to_the_repository(tmp_path: Path) -> None:
    """Loading the switch is read-only: rollback stays a file-only operation."""
    before = CONFIG_PATH.read_bytes()
    config_dir_before = sorted(path.name for path in CONFIG_PATH.parent.iterdir())
    load_same_product_policy(REPO_ROOT, RELEASE_BUSINESS_DATE)
    load_same_product_policy(REPO_ROOT, "2026-11-23")
    assert CONFIG_PATH.read_bytes() == before
    assert sorted(path.name for path in CONFIG_PATH.parent.iterdir()) == config_dir_before


def test_deployment_whitelist_covers_every_release_file() -> None:
    """When the release whitelist exists it must include the new policy files."""
    whitelist = REPO_ROOT / "scripts" / "same_product_release_whitelist.json"
    if not whitelist.is_file():
        pytest.skip("release whitelist is generated with the package")
    document = json.loads(whitelist.read_text(encoding="utf-8"))
    paths = {entry["path"] for entry in document["files"]}
    for required in (
        "app/services/customer_match_attributes.py",
        "app/services/same_product_match_policy.py",
        "config/same_product_match.json",
        "app/services/title_match_model_adapter.py",
    ):
        assert required in paths
    # Secrets and runtime state must never be deployable.
    for forbidden in (".env", "data/model.env", "data/auth_state.json", "runtime/"):
        assert not any(path.startswith(forbidden) or path.endswith(forbidden) for path in paths)
