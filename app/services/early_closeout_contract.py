"""Frozen formal-writer header contract for early closeout workbooks.

The early workbook must keep the exact formal ``record_results`` header layout.
The expected header is loaded from an independently frozen baseline snapshot,
never derived from the same runtime constants that produced the actual header.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any, Sequence


GOLD_RELATIVE_PATH = Path("config") / "early_closeout_writer_header_gold.json"
#: SHA-256 of the canonical LF-normalized gold bytes (worktree checkout may use CRLF).
GOLD_SHA256 = "21ab9aeabdff206b961810ee54e9cfdf65f24d7455bd178c334663a03161160e"


class EarlyCloseoutContractError(RuntimeError):
    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code)
        super().__init__(message or self.code)


@dataclass(frozen=True)
class FrozenHeaderLayout:
    source_headers: tuple[str, ...]
    base_headers: tuple[str, ...]
    display_headers: tuple[str, ...]
    appended_positions: tuple[int, ...]
    appended_display_headers: tuple[str, ...]
    gold_sha256: str


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def gold_path() -> Path:
    return _repo_root() / GOLD_RELATIVE_PATH


def _text_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", f"{name} must be a non-empty string list")
    return list(value)


def validate_writer_header_gold(gold: Any, *, expected_sha256: str | None = GOLD_SHA256) -> dict[str, Any]:
    """Validate the frozen snapshot's structure without consulting runtime writer constants."""

    if not isinstance(gold, dict):
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "gold must be a JSON object")
    if type(gold.get("schema_version")) is not int or gold.get("schema_version") != 1:
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "unsupported gold schema")
    if gold.get("name") != "formal_writer_record_results_headers_v1":
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "unexpected gold name")
    source = gold.get("source")
    if not isinstance(source, dict):
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "gold source is missing")
    if source.get("baseline_commit") != "19b5ceb856843e659ce236bd455be8760c265002":
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "gold baseline commit differs")
    if source.get("writer_module") != "scripts/audit_saas_excel_file.py":
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "gold writer module differs")
    writer_sha = source.get("writer_sha256")
    if not isinstance(writer_sha, str) or len(writer_sha) != 64:
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "gold writer SHA-256 is missing")
    _text_list(source.get("sample_base_headers"), "sample_base_headers")

    appended_raw = _text_list(gold.get("appended_raw_headers"), "appended_raw_headers")
    appended_display = _text_list(gold.get("appended_display_headers"), "appended_display_headers")
    base_display = _text_list(gold.get("sample_base_display_headers"), "sample_base_display_headers")
    full_sample = _text_list(gold.get("sample_display_headers"), "sample_display_headers")
    positions = gold.get("sample_appended_positions_1based")
    if not isinstance(positions, list) or not all(type(item) is int for item in positions):
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "gold positions must be integers")

    # A frozen suffix with duplicated/ambiguous names cannot identify appended
    # columns by position safely.  Any extra, missing, reordered, or duplicate
    # gold column fails before a workbook is inspected or masked.
    if len(set(appended_raw)) != len(appended_raw):
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_DUPLICATE", "appended raw headers repeat")
    if len(set(appended_display)) != len(appended_display):
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_DUPLICATE", "appended display headers repeat")
    if len(appended_raw) != len(appended_display):
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "appended raw/display lengths differ")
    if len(full_sample) != len(base_display) + len(appended_display):
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "sample header length differs")
    if full_sample != base_display + appended_display:
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "sample suffix/order differs")
    expected_positions = list(range(len(base_display) + 1, len(full_sample) + 1))
    if positions != expected_positions:
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "gold appended positions differ")

    display_names = gold.get("display_names")
    if not isinstance(display_names, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in display_names.items()
    ):
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "gold display mapping is invalid")
    sample_hash = gold.get("sample_header_row_sha256")
    actual_sample_hash = hashlib.sha256(
        json.dumps(full_sample, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if sample_hash != actual_sample_hash:
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "sample header hash differs")

    if expected_sha256 is not None:
        raw = json.dumps(gold, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
        # Windows checked-in files use CRLF.  Accept the same canonical JSON
        # with either newline spelling, but no semantic mutation.
        candidates = {
            hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            hashlib.sha256(raw.replace("\n", "\r\n").encode("utf-8")).hexdigest(),
        }
        if expected_sha256 not in candidates:
            raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_HASH_MISMATCH", "header gold differs from the frozen snapshot")
    return gold


def load_writer_header_gold(path: Path | str | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else gold_path()
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_UNREADABLE", "frozen header gold is unreadable") from exc
    canonical = raw.replace(b"\r\n", b"\n")
    if hashlib.sha256(canonical).hexdigest() != GOLD_SHA256:
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_HASH_MISMATCH", "header gold differs from the frozen snapshot")
    try:
        gold = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise EarlyCloseoutContractError("EARLY_HEADER_GOLD_INVALID", "header gold is not valid JSON") from exc
    return validate_writer_header_gold(gold, expected_sha256=GOLD_SHA256)


def frozen_header_layout(source_headers: Sequence[str], *, gold: dict[str, Any] | None = None) -> FrozenHeaderLayout:
    """Return the exact formal header layout using only the frozen snapshot.

    Filtering for base columns mirrors the frozen baseline writer's name rule;
    masking later uses the returned positional suffix only, never a name lookup.
    """

    frozen = gold if gold is not None else load_writer_header_gold()
    validate_writer_header_gold(frozen, expected_sha256=GOLD_SHA256)
    headers = [str(item) for item in source_headers]
    appended_raw = list(frozen["appended_raw_headers"])
    display_map = frozen["display_names"]
    base_raw = [header for header in headers if header not in appended_raw]
    expected = [str(display_map.get(header, header)) for header in base_raw] + list(frozen["appended_display_headers"])
    start = len(base_raw) + 1
    positions = tuple(range(start, start + len(frozen["appended_display_headers"])))
    return FrozenHeaderLayout(
        source_headers=tuple(headers),
        base_headers=tuple(base_raw),
        display_headers=tuple(expected),
        appended_positions=positions,
        appended_display_headers=tuple(frozen["appended_display_headers"]),
        gold_sha256=GOLD_SHA256 if frozen is not None else "",
    )


def header_row_values(workbook: Any, sheet_name: str = "record_results") -> list[str]:
    if sheet_name not in workbook.sheetnames:
        raise EarlyCloseoutContractError("EARLY_WRITER_LAYOUT_INVALID", f"missing {sheet_name} sheet")
    sheet = workbook[sheet_name]
    if int(sheet.max_row) < 1 or int(sheet.max_column) < 1:
        raise EarlyCloseoutContractError("EARLY_WRITER_LAYOUT_INVALID", "result sheet has no header row")
    return ["" if sheet.cell(1, column).value is None else str(sheet.cell(1, column).value) for column in range(1, int(sheet.max_column) + 1)]


def validate_header_row(
    actual_headers: Sequence[str],
    source_headers: Sequence[str],
    *,
    gold: dict[str, Any] | None = None,
) -> FrozenHeaderLayout:
    layout = frozen_header_layout(source_headers, gold=gold)
    actual = [str(item) for item in actual_headers]
    if actual != list(layout.display_headers):
        raise EarlyCloseoutContractError(
            "EARLY_WRITER_HEADER_GOLD_MISMATCH",
            "writer header row differs from the frozen baseline snapshot",
        )
    return layout


def validate_workbook_header(
    workbook: Any,
    source_headers: Sequence[str],
    *,
    gold: dict[str, Any] | None = None,
) -> FrozenHeaderLayout:
    return validate_header_row(header_row_values(workbook), source_headers, gold=gold)


__all__ = [
    "EarlyCloseoutContractError",
    "FrozenHeaderLayout",
    "GOLD_SHA256",
    "frozen_header_layout",
    "gold_path",
    "header_row_values",
    "load_writer_header_gold",
    "validate_header_row",
    "validate_workbook_header",
    "validate_writer_header_gold",
]
