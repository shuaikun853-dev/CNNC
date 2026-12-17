# -*- coding: utf-8 -*-
"""价格指数管控判定：按公告《通用物资价格指数管控品类表》给审计表行打 是/否 标签。

设计要点
--------
1. 公告表路径、是否回退 Sheet2、人工覆盖都在 `config/category_control.json` 里配置，
   不需要改代码；环境变量 `CNNC_CATEGORY_CONTROL_CONFIG` / `CNNC_CATEGORY_CONTROL_CATALOG`
   可临时覆盖路径。
2. 映射口径：审计表的 `fourCategoryId`（8 位四级类目）前 6 位 = 公告表 `小类代码`。
3. 覆盖规则：`overrides` 支持按 6 位小类代码或 8 位四级类目 ID 配置 `"是"` / `"否"`，
   用于把某个品类改成可推送，或把已标“是”的品类改成不可推送。
4. 任何配置/文件问题都不应静默：`load_category_control` 抛错，由调用方决定降级并告警。
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_CONFIG_PATH = _REPO_ROOT / "config" / "category_control.json"
ENV_CONFIG_PATH = "CNNC_CATEGORY_CONTROL_CONFIG"
ENV_CATALOG_PATH = "CNNC_CATEGORY_CONTROL_CATALOG"

MAIN_SHEET = "通用物资价格指数管控品类表"
FALLBACK_SHEET = "Sheet2"

# 公告表列号（1 起）
COL_BIG_NAME = 4
COL_MID_NAME = 6
COL_SMALL_CODE = 7
COL_SMALL_NAME = 8
COL_FLAG = 10
FALLBACK_COL_FLAG = 9

YES = "是"
NO = "否"

NOTE_CONTROLLED = "价格指数管控"
NOTE_NOT_CONTROLLED = "非价格指数管控"
NOTE_UNKNOWN_CATEGORY = "品类不在管控表"
NOTE_MISSING_CATEGORY = "品类编码缺失"
NOTE_OVERRIDE_YES = "人工改为是"
NOTE_OVERRIDE_NO = "人工改为否"


class CategoryControlError(RuntimeError):
    """配置或管控表不可用时抛出，调用方据此降级并告警。"""


@dataclass(frozen=True)
class CategoryControlDecision:
    controlled: str          # "是" / "否"
    note: str                # 给人看的原因
    small_code: str = ""
    small_name: str = ""
    mid_name: str = ""
    big_name: str = ""
    source: str = ""         # 主表 / Sheet2 / 人工配置 / 未匹配

    @property
    def push_allowed(self) -> bool:
        return self.controlled == YES


@dataclass(frozen=True)
class CategoryControlConfig:
    enabled: bool
    catalog_xlsx: Path | None
    include_sheet2: bool
    mark_scope: str          # "row" 整行标红 / "cell" 只标该列
    fail_fill_color: str     # RRGGBB
    overrides: Mapping[str, str]

    @property
    def overrides_key(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self.overrides.items()))


def _norm(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return text


def _coerce_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "是"}:
        return True
    if text in {"0", "false", "no", "off", "否"}:
        return False
    return default


def load_config(path: Path | str | None = None) -> CategoryControlConfig:
    """读取配置。文件不存在时返回 enabled=False，保持出表行为与历史一致。"""
    configured = path or os.getenv(ENV_CONFIG_PATH) or DEFAULT_CONFIG_PATH
    config_path = Path(configured)
    if not config_path.is_file():
        logger.warning(
            "category-control config missing at %s; controlled-category "
            "handling is disabled (explicit degraded default)",
            config_path,
        )
        return CategoryControlConfig(
            enabled=False,
            catalog_xlsx=None,
            include_sheet2=True,
            mark_scope="row",
            fail_fill_color="FF9999",
            overrides={},
        )
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # JSON 写错必须暴露，不能静默关掉
        raise CategoryControlError(f"价格指数管控配置无法解析：{config_path}：{exc}") from exc
    if not isinstance(payload, Mapping):
        raise CategoryControlError(f"价格指数管控配置必须是 JSON 对象：{config_path}")

    enabled = _coerce_bool(payload.get("enabled"), True)
    catalog_raw = os.getenv(ENV_CATALOG_PATH) or payload.get("catalog_xlsx") or ""
    catalog_xlsx = Path(str(catalog_raw)) if str(catalog_raw).strip() else None

    overrides_raw = payload.get("overrides") or {}
    if not isinstance(overrides_raw, Mapping):
        raise CategoryControlError("配置 overrides 必须是 {类目编码: 是/否} 的对象")
    overrides: dict[str, str] = {}
    bad: list[str] = []
    for raw_code, raw_value in overrides_raw.items():
        code = _norm(raw_code)
        value = _norm(raw_value)
        if len(code) not in {6, 8} or value not in {YES, NO}:
            bad.append(f"{raw_code}={raw_value}")
            continue
        overrides[code] = value
    if bad:
        raise CategoryControlError(f"配置 overrides 存在非法项（编码须 6/8 位，值须 是/否）：{', '.join(bad)}")

    mark_scope = _norm(payload.get("mark_scope")) or "row"
    if mark_scope not in {"row", "cell"}:
        raise CategoryControlError(f"配置 mark_scope 只能是 row 或 cell：{mark_scope}")
    color = _norm(payload.get("fail_fill_color")) or "FF9999"
    if len(color) != 6:
        raise CategoryControlError(f"配置 fail_fill_color 须为 6 位十六进制：{color}")

    return CategoryControlConfig(
        enabled=enabled,
        catalog_xlsx=catalog_xlsx,
        include_sheet2=_coerce_bool(payload.get("include_sheet2"), True),
        mark_scope=mark_scope,
        fail_fill_color=color.upper(),
        overrides=overrides,
    )


@dataclass(frozen=True)
class _Row:
    big: str
    mid: str
    small: str
    flag: str
    source: str


class CategoryControlIndex:
    """公告品类表的只读索引。"""

    def __init__(self, rows: Mapping[str, _Row], overrides: Mapping[str, str]) -> None:
        self._rows = dict(rows)
        self._overrides = dict(overrides)

    def __len__(self) -> int:
        return len(self._rows)

    @classmethod
    def load(cls, catalog_xlsx: Path, *, include_sheet2: bool, overrides: Mapping[str, str]) -> "CategoryControlIndex":
        from openpyxl import load_workbook

        path = Path(catalog_xlsx)
        if not path.is_file():
            raise CategoryControlError(f"价格指数管控品类表不存在：{path}")
        try:
            workbook = load_workbook(path, read_only=True, data_only=True)
        except Exception as exc:  # 文件被占用/损坏都要明确报出来
            raise CategoryControlError(f"价格指数管控品类表无法打开：{path}：{exc}") from exc

        rows: dict[str, _Row] = {}
        try:
            sheets = [MAIN_SHEET] + ([FALLBACK_SHEET] if include_sheet2 else [])
            for sheet_name in sheets:
                if sheet_name not in workbook.sheetnames:
                    if sheet_name == MAIN_SHEET:
                        raise CategoryControlError(f"管控表缺少工作表「{MAIN_SHEET}」：{path}")
                    continue
                sheet = workbook[sheet_name]
                flag_col = COL_FLAG if sheet_name == MAIN_SHEET else FALLBACK_COL_FLAG
                for values in sheet.iter_rows(min_row=2, values_only=True):
                    if not values:
                        continue
                    def pick(col: int) -> str:
                        return _norm(values[col - 1]) if len(values) >= col else ""

                    code = pick(COL_SMALL_CODE)
                    if not code:
                        continue
                    rows[code] = _Row(
                        big=pick(COL_BIG_NAME),
                        mid=pick(COL_MID_NAME),
                        small=pick(COL_SMALL_NAME),
                        flag=pick(flag_col),
                        source=sheet_name,
                    )
        finally:
            workbook.close()

        if not rows:
            raise CategoryControlError(f"价格指数管控品类表没有解析到任何品类：{path}")
        return cls(rows, overrides)

    def resolve(self, four_category_id: Any) -> CategoryControlDecision:
        four = _norm(four_category_id)
        if not four:
            return CategoryControlDecision(controlled=NO, note=NOTE_MISSING_CATEGORY, source="未匹配")

        small_code = four[:6]
        row = self._rows.get(small_code)
        if row is None:
            return CategoryControlDecision(controlled=NO, note=NOTE_UNKNOWN_CATEGORY, small_code=small_code, source="未匹配")

        base = CategoryControlDecision(
            controlled=YES if row.flag == YES else NO,
            note=NOTE_CONTROLLED if row.flag == YES else NOTE_NOT_CONTROLLED,
            small_code=small_code,
            small_name=row.small,
            mid_name=row.mid,
            big_name=row.big,
            source=row.source,
        )
        override = self._overrides.get(four) or self._overrides.get(small_code)
        if override is None:
            return base
        if override == YES:
            return CategoryControlDecision(
                controlled=YES, note=NOTE_OVERRIDE_YES, small_code=base.small_code,
                small_name=base.small_name, mid_name=base.mid_name, big_name=base.big_name, source="人工配置",
            )
        return CategoryControlDecision(
            controlled=NO, note=NOTE_OVERRIDE_NO, small_code=base.small_code,
            small_name=base.small_name, mid_name=base.mid_name, big_name=base.big_name, source="人工配置",
        )


_INDEX_CACHE: dict[tuple[str, float, int, bool, tuple[tuple[str, str], ...]], CategoryControlIndex] = {}


def build_index(config: CategoryControlConfig) -> CategoryControlIndex:
    if not config.enabled:
        raise CategoryControlError("价格指数管控未启用")
    if config.catalog_xlsx is None:
        raise CategoryControlError("配置缺少 catalog_xlsx（价格指数管控品类表路径）")
    path = Path(config.catalog_xlsx)
    stat = path.stat() if path.is_file() else None
    key = (
        str(path.resolve()) if stat else str(path),
        stat.st_mtime if stat else 0.0,
        stat.st_size if stat else 0,
        config.include_sheet2,
        config.overrides_key,
    )
    cached = _INDEX_CACHE.get(key)
    if cached is not None:
        return cached
    index = CategoryControlIndex.load(path, include_sheet2=config.include_sheet2, overrides=config.overrides)
    _INDEX_CACHE.clear()  # 只保留一个版本，避免管控表频繁改动后缓存膨胀
    _INDEX_CACHE[key] = index
    return index


@dataclass(frozen=True)
class CategoryControl:
    """出表时使用的管控上下文；`index` 为 None 表示未启用/加载失败。"""

    config: CategoryControlConfig | None
    index: CategoryControlIndex | None
    warning: str = ""

    @property
    def active(self) -> bool:
        return self.index is not None

    def resolve(self, four_category_id: Any) -> CategoryControlDecision:
        if self.index is None:
            return CategoryControlDecision(controlled=NO, note=NOTE_MISSING_CATEGORY)
        return self.index.resolve(four_category_id)


def load_category_control(path: Path | str | None = None) -> CategoryControl:
    """Load the config; any degradation is explicit and logged as WARNING.

    A missing/broken config/catalog must never look like "nothing is
    controlled" without a trace: the returned ``warning`` text is preserved and
    one WARNING line (config path + reason) is emitted for operators/evidence.
    """
    control = _load_category_control(path)
    if control.warning:
        logger.warning("category-control config degraded: %s", control.warning)
    return control


def _load_category_control(path: Path | str | None = None) -> CategoryControl:
    """读取配置并建索引；所有异常降级为未启用并带上告警文本。"""
    try:
        config = load_config(path)
    except CategoryControlError as exc:
        return CategoryControl(None, None, warning=str(exc))
    if not config.enabled:
        return CategoryControl(None, None, warning="")
    try:
        index = build_index(config)
    except CategoryControlError as exc:
        return CategoryControl(config, None, warning=str(exc))
    except OSError as exc:
        return CategoryControl(config, None, warning=f"价格指数管控品类表读取失败：{exc}")
    return CategoryControl(config, index, warning="")


def reset_cache() -> None:
    """测试用：清空索引缓存。"""
    _INDEX_CACHE.clear()
