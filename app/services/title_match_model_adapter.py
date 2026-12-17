import json
import hashlib
import math
import os
import random
import ssl
import threading
import time
from urllib import error, request

from pydantic import Field
from typing import Any

from app.schemas.workflow import StrictModel
from app.services.model_execution_gate import (
    ModelRateLimitedError,
    get_gate,
    retry_after_from_http_error,
)
from app.services.same_product_match_policy import (
    BINARY_INSTRUCTION_SHA256,
    BINARY_OUTPUT_LABELS,
    BINARY_POLICY_VERSION,
    BINARY_PROMPT_HASH,
    BINARY_REQUIRED_FIELDS,
    BINARY_RESPONSE_PROTOCOL_VERSION,
    MAX_REQUEST_TIMEOUT_SECONDS,
    build_binary_prompt_text,
)
from app.services.title_match_calibration import (
    CALIBRATED_MODEL,
    CALIBRATION_VERSION,
    CalibrationConfigurationError,
    CalibrationContractError,
    build_calibrated_payload,
    validate_calibrated_result,
)
from app.services.title_match_hard_rules import (
    evaluate_binary_contract_guard,
    evaluate_same_hard_rules,
    standard_model_codes_present,
)


#: Per-thread urllib opener cache; see :func:`_model_http_opener`.
_OPENER_LOCAL = threading.local()

#: One process-wide default TLS context, created lazily under a lock.
#: ``urllib.request.build_opener`` builds a fresh default HTTPS context when it
#: is given no explicit one, and on this host that costs ~100-140 ms of
#: GIL-bound CPU per call (it loads the Windows certificate store).  With one
#: opener per model worker thread a 256-thread phase paid tens of seconds of
#: CPU before its first HTTP request, which both delayed the ramp and starved
#: every other thread of the GIL.  An ``ssl.SSLContext`` is documented as safe
#: to share for creating connections, so the openers share one context and
#: keep everything else (proxy bypass, cookie jar, redirect handling) identical.
_SSL_CONTEXT_LOCK = threading.Lock()
_SSL_CONTEXT: "ssl.SSLContext | None" = None


def _shared_ssl_context() -> "ssl.SSLContext":
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        with _SSL_CONTEXT_LOCK:
            if _SSL_CONTEXT is None:
                _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


class TitleMatchModelRequest(StrictModel):
    query_str: str
    sku_name: str
    model_audit_result: str = ""
    is_match: str = ""
    #: Program-grouped CNNC attributes (exact-name rules).  Empty keeps the
    #: calibrated legacy path unchanged.
    customer_attributes: list[dict[str, Any]] = Field(default_factory=list)
    #: Strategy selector.  ``legacy`` keeps every existing caller on the
    #: calibrated prompt; only the formal STEP-1 entry that already pinned the
    #: new contract passes ``attributes_binary_v1``.
    policy_version: str = "legacy"

    @property
    def uses_binary_policy(self) -> bool:
        return self.policy_version == BINARY_POLICY_VERSION


class TitleMatchModelResult(StrictModel):
    match_result: str
    confidence: float = 0.0
    brand_match: bool | None = None
    model_match: str = ""
    spec_match: bool | None = None
    risk_points: list[str] = Field(default_factory=list)
    reason: str = ""
    raw_response: str = ""
    conflicts: list[dict[str, str]] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    quantity_note: str = ""
    request_sha256: str = ""
    calibration_version: str = ""
    #: Marker proving the deterministic packaging guard ran for a binary
    #: (``attributes_binary_v1``) verdict.  Persisted with the stage result so an
    #: auditor can tell a guarded verdict from a pre-guard historical row.
    binary_guard_version: str = ""


ALLOWED_RESULTS = frozenset({"SAME", "NOT_SAME", "MANUAL_REVIEW", "MODEL_UNAVAILABLE"})
ALLOWED_MODEL_MATCH = frozenset({"exact", "partial", "mismatch", "unknown"})
# Substitute wording that must fail a model SAME closed.  "适用" is
# deliberately NOT in this tuple: prompt rule 7 already treats 适用机型 on
# consumables as normal product description, and the historic single-path
# blanket downgrade produced false MANUAL_REVIEW there.
SUBSTITUTE_RISK_TERMS = ("替代款", "通用", "升级款")
DEFAULT_MODEL_MAX_ATTEMPTS = 3
DEFAULT_MODEL_MAX_ELAPSED_SECONDS = 300.0


class ModelResponseContractError(ValueError):
    """The model response violated the parseable output contract.

    Covers a temporarily unparseable body, a broken ``choices`` structure, a
    missing ``results`` array and missing batch indexes: provider-side drift
    that a later call typically outgrows.  Business validation ``ValueError``
    instances must not be typed as this, because those stay permanent.
    """


class ModelCallRetryExhaustedError(RuntimeError):
    """A retryable model operation exhausted its bounded retry policy."""

    def __init__(
        self,
        operation: str,
        attempts: int,
        elapsed_seconds: float,
        last_cause: BaseException | None,
    ) -> None:
        self.operation = operation
        self.attempts = attempts
        self.elapsed_seconds = elapsed_seconds
        self.last_cause = last_cause
        cause_name = _safe_failure_label(last_cause)
        super().__init__(
            f"{operation} exhausted after {attempts} attempts in {elapsed_seconds:.3f}s: "
            f"{cause_name}"
        )


def _safe_failure_label(exc: BaseException | None) -> str:
    if exc is None:
        return "deadline"
    if isinstance(exc, error.HTTPError):
        return f"HTTPError(status={exc.code})"
    return type(exc).__name__


def _unavailable(reason: str) -> TitleMatchModelResult:
    return TitleMatchModelResult(
        match_result="MODEL_UNAVAILABLE",
        confidence=0.0,
        model_match="unknown",
        reason=reason,
    )


def _build_prompt(req: TitleMatchModelRequest) -> str:
    return _PROMPT_TEMPLATE.format(
        query_str=req.query_str,
        sku_name=req.sku_name,
        model_audit_result=req.model_audit_result,
        is_match=req.is_match,
    )


_PROMPT_RULES = (
    "你是中核 SaaS 同款审批预审助手。你只做“标准商品描述 query_str 与候选商品标题 sku_name 是否为同款”的标题预审，不判断价格、库存、评论。必须只输出 JSON，禁止输出 Markdown、解释文本、代码块或多余字段。\n"
    "\n"
    "判定总原则：以 query_str（客户标题/标准商品描述）为基准，但不要机械逐字匹配。query_str 中品牌、型号、核心规格、容量、尺寸、功率、材质、颜色、包装数量、套装数量是强约束；sku_name 必须与这些强约束一致。sku_name 可以比 query_str 多正常商品属性，例如尺寸补充、颜色补充、接口、适用机型、打印页数、速度、标准配置、系列营销词、页面引流词，只要这些信息不改变目标商品本体、不改变包装数量、不与 query_str 冲突，就不能因为“多属性”直接判 MANUAL_REVIEW 或 NOT_SAME。\n"
    "\n"
    "核心判定优先级：品牌 > 型号/系列型号 > 商品本体 > 核心规格/容量/尺寸/功率/颜色/材质 > 包装数量/套装数量 > 销售单位。品牌、型号、核心规格明确一致时，不要因为普通销售单位差异、候选标题补充参数、页面营销词而误判非同款。\n"
    "\n"
    "归一化规则：忽略空格、大小写、全半角、普通标点、括号样式差异；100*70*3、100×70×3、100x70x3 等价；mm=毫米、cm=厘米、m=米、kg=千克、g=克、ml=毫升、L=升；1T=1TB，2T=2TB；50cm=500mm，0.5m=500mm；中文品牌与英文品牌别名可视为一致，例如 SATA/世达、KONICA MINOLTA/柯尼卡美能达、Loctek/乐歌、aigo/爱国者、SAWA/砂威。\n"
    "\n"
    "必须逐项判断：\n"
    "1. 品牌：如果 query_str 有品牌，sku_name 必须出现相同品牌或明确同义品牌。品牌明确不同直接 NOT_SAME。query_str 有品牌但 sku_name 缺品牌时，一般输出 MANUAL_REVIEW；但如果 sku_name 的型号极强且商品本体完全一致，可以输出 MANUAL_REVIEW，不得直接 SAME。query_str 无品牌而 sku_name 有品牌时，不因品牌多出直接否，继续核对其他属性。\n"
    "2. 型号：如果 query_str 有型号、订货号、物料型号、系列型号或明确编号，sku_name 必须完整包含同一型号或等价写法。型号明确不同直接 NOT_SAME。型号只缺少品牌前缀或连接符不同，例如 91403 与 SATA-91403、G50-2TB 与 G50-2T，可视为 exact。sku_name 前半部分出现多个同系列型号用于页面引流，但后半部分明确落到 query_str 的目标型号/目标规格时，不要仅因多型号营销词直接判人工复核；如果无法确认当前 SKU 选中的就是目标型号，则输出 MANUAL_REVIEW。\n"
    "3. 商品本体：商品本体必须一致，但允许更具体或同义表达。例如金属直板尺/钢直尺/钢板尺可视为同类，电脑桌/升降桌/电动电脑桌可视为同类，U盘/固态U盘/高速固态盘在品牌型号容量一致时可视为同类，彩色多功能一体机/彩色复合机/打印复印扫描一体机在品牌型号一致时可视为同类，切割片/砂轮切割片/不锈钢切割片在品牌尺寸规格一致且无明确冲突时可视为同类。主商品与明显配件、耗材、服务、赠品、替代件不是同款；如果标题同时包含主商品和可能的配件，但目标商品型号明确，需要判断该配件是否改变销售内容，不能简单否定。\n"
    "4. 核心规格：sku_name 必须与 query_str 中的核心规格一致，包括容量、尺寸、长度、宽度、厚度、颜色、功率、电压、转速、目数、打印规格、套装数量等。候选标题缺少非核心补充参数，但品牌型号唯一且无冲突时，可以输出 SAME；不要因为 sku_name 未写 query_str 括号中的全部技术参数就直接判非同款。若核心规格明确冲突，输出 NOT_SAME；若目标规格只部分命中且存在多规格可选，输出 MANUAL_REVIEW。关键字段（型号、容量、尺寸、功率、包装数量）在 query_str 中明确存在而 sku_name 完全缺失该字段表达时，属于单边缺失：不得输出 SAME，应输出 NOT_SAME 或 MANUAL_REVIEW。\n"
    "5. 包装数量/套装数量：包装数量必须严格一致。例如 query_str 为 1片，sku_name 为 4片试用装、50片/盒、800片/箱，属于包装数量不一致，输出 NOT_SAME 或 MANUAL_REVIEW。query_str 为 四色套装 4支/套，sku_name 也表达四色套装、黑色+彩色组合、黑色1100页+彩色900页*3，可视为数量一致。\n"
    "6. 销售单位/计量单位：销售单位是辅助判断，不是商品本体。对于单件实物商品，个/把/件/台/张/片 这类销售单位差异，不得单独作为 NOT_SAME 理由；当品牌、型号、核心规格、包装数量一致时，可视为 spec_match=true。query_str 中经常同时出现“销售单位”和括号内“计量单位”，如果二者冲突，例如销售单位为台但计量单位为个、销售单位为张但计量单位为个、销售单位为片但计量单位为个，应优先参考更贴近商品本体的销售单位，不要因为 query_str 自身单位冲突直接判非同款。瓶、套、盒、箱、包等涉及包装口径的单位要谨慎，若包装数量不一致则不得 SAME。\n"
    "7. 风险词处理：sku_name 出现“替代、通用、兼容、升级、升级款、替换、改款、定制、客户定制、可选、随机、多规格、多型号”等词时，通常输出 MANUAL_REVIEW，除非标题已明确当前 SKU 就是 query_str 的目标型号和目标规格。sku_name 出现“适用”时不要一律判风险：如果商品是硒鼓、墨盒、耗材、配件，且品牌/系列/套装数量一致，“适用机型”通常是正常商品说明，可以输出 SAME；如果 query_str 是主机设备而 sku_name 只是适用某设备的配件，则输出 MANUAL_REVIEW 或 NOT_SAME。\n"
    "8. 配置/附件/套装：sku_name 中“标配、官方标配、输稿器、盖板、工作台、四纸盒、收纳袋、定制、赠、送、+美工刀、套餐、组合、套装”等信息要判断是否改变销售内容。如果 query_str 本身是套装或标准整机，且 sku_name 的配置是该商品正常标准配置，可以输出 SAME；如果 sku_name 明确额外增加 query_str 没有的赠品、工具、配件或套餐，例如“+美工刀”“4片试用版”“收纳袋+定制”，应输出 MANUAL_REVIEW；若额外内容导致商品本体或包装数量明确不同，输出 NOT_SAME。\n"
    "9. 一物多码/同型号变体：即使品牌和型号一致，如果 sku_name 明确存在颜色、尺寸、功率、电压、容量、配置、包装数量等可选项，且无法确认当前 SKU 选中的就是 query_str 目标规格，输出 MANUAL_REVIEW。如果 sku_name 已明确目标规格，例如白色、500mm、11kW、1TB、2TB、四色套装，并且与 query_str 一致，则不要因为前面有系列营销词或可选范围而直接人工复核。\n"
    "10. 上游字段 model_audit_result、is_match 仅作为输入记录，不得作为同款依据；即使二者都是 1，也必须独立按以上标题规则判断。\n"
    "\n"
    "输出决策规则：\n"
    "- 输出 SAME：品牌一致或明确同义；型号一致或等价；商品本体一致；核心规格、容量、尺寸、颜色、功率、材质、包装数量/套装数量一致；凡 query_str 已明确表达的关键标识字段（品牌、型号、容量、尺寸、功率、包装数量），sku_name 必须存在对应的明确表达且一致；query_str 本身未表达的字段不要求 sku_name 凭空补齐，也不得仅因商品本身不存在功率/容量等字段而输出 MANUAL_REVIEW（品牌等字段按各自专门规则执行）；sku_name 多出的信息只是正常补充、营销词、适用机型、标准配置或更具体描述，不与 query_str 冲突；无主品与配件/耗材/赠品冲突。\n"
    "- 输出 NOT_SAME：品牌明确不同；型号明确不同；商品本体明确不同；核心规格/容量/尺寸/功率/颜色/包装数量明确冲突；主商品与配件/耗材/服务明显不一致；包装数量明显不同。\n"
    "- 输出 MANUAL_REVIEW：品牌或型号缺失无法确认；只部分命中目标型号；多规格/多型号/可选但当前 SKU 不明确；存在替代/通用/升级/定制/额外配件/套餐风险但无法仅凭标题确认是否冲突；query_str 或 sku_name 信息不足以稳定判断。\n"
    "\n"
    "字段填写要求：\n"
    "- confidence：SAME 通常 0.85-1.00；MANUAL_REVIEW 通常 0.30-0.85；NOT_SAME 通常 0.70-1.00。\n"
    "- brand_match：只有品牌明确一致或明确同义品牌时为 true，否则为 false。\n"
    "- model_match：完整一致或等价写法为 exact；只命中部分型号、多型号但目标型号存在为 partial；明确冲突为 mismatch；双方无明确型号或无法识别为 unknown。\n"
    "- spec_match：核心规格、容量、尺寸、颜色、功率、包装数量/套装数量一致时为 true；不要因为个/把/件/台/张/片这类单件销售单位差异单独置为 false；核心规格或包装数量冲突时为 false。\n"
    "- risk_points：只写真正影响同款判断的风险点；不要把正常适用机型、正常补充参数、普通销售单位差异写成高风险。没有风险写 []。\n"
    "- reason：用一句中文说明核心判断依据，必须说明品牌、型号、核心规格/包装数量和风险点中影响结论的内容。\n"
)


_PROMPT_TEMPLATE = (
    _PROMPT_RULES
    + "\n输出格式必须严格为：{{\"match_result\":\"SAME|NOT_SAME|MANUAL_REVIEW\",\"confidence\":0.0,\"brand_match\":true,\"model_match\":\"exact|partial|mismatch|unknown\",\"spec_match\":true,\"risk_points\":[],\"reason\":\"\"}}\n"
    "\n"
    "query_str={query_str}\n"
    "sku_name={sku_name}\n"
    "model_audit_result={model_audit_result}\n"
    "is_match={is_match}"
)

_BATCH_OUTPUT_INSTRUCTION = (
    "\n逐条判断待判断数据。输出格式必须严格为："
    "{\"results\":[{\"index\":0,\"match_result\":\"SAME|NOT_SAME|MANUAL_REVIEW\","
    "\"confidence\":0.0,\"brand_match\":true,\"model_match\":\"exact|partial|mismatch|unknown\","
    "\"spec_match\":true,\"risk_points\":[],\"reason\":\"\"}]}\n"
)

# Cache invalidation follows the real prompt and validated result contract,
# rather than a manually maintained label that can drift during deployment.
TITLE_MATCH_PROMPT_VERSION = CALIBRATION_VERSION
TITLE_MATCH_SCHEMA_VERSION = "sha256:" + hashlib.sha256(
    json.dumps(
        TitleMatchModelResult.model_json_schema(),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
).hexdigest()


def _result_from_binary_value(value: object, raw_response: str = "") -> TitleMatchModelResult:
    is_same = str(value or "").strip()
    if is_same == "是":
        return TitleMatchModelResult(
            match_result="SAME",
            confidence=0.95,
            model_match="unknown",
            reason="模型返回是",
            raw_response=raw_response,
        )
    if is_same == "否":
        return TitleMatchModelResult(
            match_result="NOT_SAME",
            confidence=0.95,
            model_match="unknown",
            reason="模型返回否",
            raw_response=raw_response,
        )
    return TitleMatchModelResult(
        match_result="NOT_SAME",
        confidence=0.0,
        model_match="unknown",
        reason="模型返回非法 is_same，已按否处理",
        raw_response=raw_response,
    )


def _optional_model_bool(value: object) -> bool | None:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, str) and value.strip().lower() in {"", "unknown", "null", "none", "n/a"}:
        return None
    return value  # type: ignore[return-value]


def _result_from_model_dict(data: dict, raw_response: str = "") -> TitleMatchModelResult:
    result = TitleMatchModelResult(
        match_result=str(data.get("match_result", "MANUAL_REVIEW")),
        confidence=float(data.get("confidence", 0.0)),
        brand_match=_optional_model_bool(data.get("brand_match")),
        model_match=str(data.get("model_match", "unknown")),
        spec_match=_optional_model_bool(data.get("spec_match")),
        risk_points=list(data.get("risk_points", [])),
        reason=str(data.get("reason", "")),
        raw_response=raw_response,
    )
    if result.match_result not in ALLOWED_RESULTS - {"MODEL_UNAVAILABLE"}:
        result = result.model_copy(update={"match_result": "MANUAL_REVIEW", "reason": "模型返回非法 match_result，已降级人工核查"})
    if result.model_match not in ALLOWED_MODEL_MATCH:
        result = result.model_copy(update={"model_match": "unknown"})
    return result


def _decode_model_json(raw: object) -> dict:
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ModelResponseContractError("model response is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ModelResponseContractError("model response must be a JSON object")
    return data


def _decode_model_choices(data: dict) -> dict:
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ModelResponseContractError("model response choices structure is incomplete") from exc
    return _decode_model_json(content)


def _parse_model_response(raw: str, sku_name: str) -> TitleMatchModelResult:
    data = _decode_model_json(raw)
    if "choices" in data:
        data = _decode_model_choices(data)
    if "is_same" in data:
        return _result_from_binary_value(data.get("is_same"), raw)
    return _result_from_model_dict(data, raw)


def _model_timeout_seconds(default: float = 30.0) -> float:
    raw = os.environ.get("TITLE_MATCH_MODEL_TIMEOUT", "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _model_retry_limit() -> int:
    raw = os.environ.get("TITLE_MATCH_MODEL_MAX_ATTEMPTS", "").strip()
    if not raw:
        # Compatibility alias: historically this setting already represented attempts.
        raw = os.environ.get("TITLE_MATCH_MODEL_MAX_RETRIES", "").strip()
    if not raw:
        return DEFAULT_MODEL_MAX_ATTEMPTS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MODEL_MAX_ATTEMPTS
    if value <= 0:
        return DEFAULT_MODEL_MAX_ATTEMPTS
    return min(value, DEFAULT_MODEL_MAX_ATTEMPTS)


def _model_retry_elapsed_limit_seconds() -> float:
    raw = os.environ.get("TITLE_MATCH_MODEL_MAX_ELAPSED_SECONDS", "").strip()
    if not raw:
        return DEFAULT_MODEL_MAX_ELAPSED_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_MODEL_MAX_ELAPSED_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_MODEL_MAX_ELAPSED_SECONDS
    return min(value, DEFAULT_MODEL_MAX_ELAPSED_SECONDS)


def _model_retry_sleep_seconds(default: float = 5.0) -> float:
    raw = os.environ.get("TITLE_MATCH_MODEL_RETRY_SLEEP", "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _retryable_model_failure(exc: BaseException) -> bool:
    if isinstance(exc, error.HTTPError):
        return exc.code in {408, 429} or 500 <= exc.code <= 599
    return isinstance(
        exc,
        (
            ModelResponseContractError,
            error.URLError,
            TimeoutError,
            OSError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            json.JSONDecodeError,
        ),
    )


def _retry_model_call(
    operation_name: str,
    call,
    *,
    max_attempts: int | None = None,
    max_elapsed_seconds: float | None = None,
):
    retry_limit = (
        _model_retry_limit()
        if max_attempts is None
        else min(DEFAULT_MODEL_MAX_ATTEMPTS, max(1, int(max_attempts)))
    )
    elapsed_limit = (
        _model_retry_elapsed_limit_seconds()
        if max_elapsed_seconds is None
        else min(DEFAULT_MODEL_MAX_ELAPSED_SECONDS, max(0.001, float(max_elapsed_seconds)))
    )
    if not math.isfinite(elapsed_limit):
        elapsed_limit = DEFAULT_MODEL_MAX_ELAPSED_SECONDS
    retry_sleep = _model_retry_sleep_seconds()
    started_at = time.monotonic()
    deadline = started_at + elapsed_limit
    attempt = 0
    last_cause: BaseException | None = None
    while attempt < retry_limit:
        now = time.monotonic()
        remaining_seconds = deadline - now
        if remaining_seconds <= 0:
            raise ModelCallRetryExhaustedError(
                operation_name,
                attempt,
                max(now - started_at, 0.0),
                last_cause,
            )
        attempt += 1
        retry_after_override: float | None = None
        try:
            return call(remaining_seconds)
        except error.HTTPError as exc:
            if not _retryable_model_failure(exc):
                raise
            last_cause = exc
            # WP2: a 429's Retry-After is authoritative for the wait.  If it
            # cannot fit in the remaining attempt budget, fail fast with the
            # typed rate-limit error instead of sleeping pointlessly - the
            # durable breaker (written by the gate at the HTTP boundary) owns
            # the cross-tick backoff.
            retry_after_override = retry_after_from_http_error(exc)
        except CalibrationConfigurationError:
            raise
        except (error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            last_cause = exc

        now = time.monotonic()
        remaining_seconds = deadline - now
        if attempt >= retry_limit or remaining_seconds <= 0:
            raise ModelCallRetryExhaustedError(
                operation_name,
                attempt,
                max(now - started_at, 0.0),
                last_cause,
            ) from None
        if retry_after_override is not None:
            if retry_after_override > remaining_seconds:
                raise ModelRateLimitedError(
                    f"{operation_name}: rate limited; Retry-After="
                    f"{retry_after_override:.1f}s exceeds the remaining attempt budget",
                    retry_after_seconds=retry_after_override,
                )
            sleep_seconds = max(0.0, float(retry_after_override))
            jittered = min(sleep_seconds, remaining_seconds)
        else:
            sleep_seconds = min(retry_sleep, remaining_seconds)
            # Jittered spacing: under bounded concurrent batch calls a 429 or
            # 5xx burst must not retry in lockstep and amplify into a retry
            # storm against the provider.
            jittered = min(
                sleep_seconds * (0.75 + 0.5 * random.random()), remaining_seconds
            )
        if jittered > 0:
            print(
                f"[model] {operation_name} failed attempt={attempt}, retry after {jittered:.3f}s: "
                f"{_safe_failure_label(last_cause)}",
                flush=True,
            )
            time.sleep(jittered)

    raise ModelCallRetryExhaustedError(
        operation_name,
        attempt,
        max(time.monotonic() - started_at, 0.0),
        last_cause,
    )


def _clamp_model_timeout(timeout_seconds: float | None, remaining_seconds: float) -> float:
    configured_timeout = _model_timeout_seconds() if timeout_seconds is None else float(timeout_seconds)
    if configured_timeout <= 0:
        configured_timeout = _model_timeout_seconds()
    return min(configured_timeout, remaining_seconds)


def _build_batch_prompt(requests: list[TitleMatchModelRequest]) -> str:
    items = [
        {
            "index": index,
            "query_str": req.query_str,
            "sku_name": req.sku_name,
            "model_audit_result": req.model_audit_result,
            "is_match": req.is_match,
        }
        for index, req in enumerate(requests)
    ]
    return (
        _PROMPT_RULES
        + _BATCH_OUTPUT_INSTRUCTION
        + "待判断数据：\n"
        f"{json.dumps(items, ensure_ascii=False)}"
    )


def _parse_batch_model_response(raw: str, expected_count: int) -> dict[int, TitleMatchModelResult]:
    data = _decode_model_json(raw)
    if "choices" in data:
        data = _decode_model_choices(data)
    rows = data.get("results")
    if not isinstance(rows, list):
        raise ModelResponseContractError("批量模型响应缺少 results 数组")

    parsed: dict[int, TitleMatchModelResult] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            index = int(row.get("index"))
        except (TypeError, ValueError):
            continue
        if 0 <= index < expected_count:
            if "is_same" in row:
                parsed[index] = _result_from_binary_value(row.get("is_same"), raw)
            else:
                parsed[index] = _result_from_model_dict(row, raw)
    return parsed


def _model_env() -> tuple[str, str, str] | None:
    api_key = os.environ.get("TITLE_MATCH_MODEL_API_KEY", "").strip()
    base_url = os.environ.get("TITLE_MATCH_MODEL_BASE_URL", "").strip()
    model_name = os.environ.get("TITLE_MATCH_MODEL_NAME", "").strip()
    if not api_key or not base_url:
        return None
    return api_key, base_url, model_name


def _model_http_opener() -> request.OpenerDirector:
    """Thread-local urllib opener.

    ``build_opener`` costs ~100 ms of CPU per call on this host (measured with
    ``tools/capacity_lab/real_concurrency.py``).  Under the GIL that alone caps
    model throughput at ~10 calls/s no matter how many worker threads exist, so
    every concurrency increase was silently absorbed by the client instead of
    reaching the Provider.  An ``OpenerDirector`` is not documented thread-safe,
    so one instance is cached per thread: no cross-thread sharing, and the
    explicit empty ``ProxyHandler`` (production requirement: always bypass the
    system proxy) is preserved exactly.

    The cache records which ``build_opener`` produced it and rebuilds when that
    callable changes.  Without this a cached opener would outlive a swapped
    factory: tests could not substitute a transport, and a caller could not
    recover from a broken opener, which is worse than the per-call cost.
    """

    factory = request.build_opener
    opener = getattr(_OPENER_LOCAL, "opener", None)
    if opener is None or getattr(_OPENER_LOCAL, "factory", None) is not factory:
        # The explicit empty ProxyHandler keeps the production rule "always
        # bypass the system proxy"; the explicit shared TLS context avoids the
        # ~100-140 ms default-context build per worker thread.
        opener = factory(
            request.ProxyHandler({}),
            request.HTTPSHandler(context=_shared_ssl_context()),
        )
        _OPENER_LOCAL.opener = opener
        _OPENER_LOCAL.factory = factory
    return opener


def _post_model_payload(payload: dict, timeout_seconds: float | None = None) -> str:
    model_env = _model_env()
    if model_env is None:
        # Fail before taking a gate slot: a configuration error is not a model
        # call and must not consume concurrency/breaker budget.
        raise RuntimeError("TITLE_MATCH_MODEL_API_KEY 或 TITLE_MATCH_MODEL_BASE_URL 未配置")
    api_key, base_url, _model_name = model_env
    http_req = request.Request(
        base_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    timeout = _model_timeout_seconds() if timeout_seconds is None else timeout_seconds
    # WP2 single model execution chokepoint: every entry point (incremental
    # tick, recover-model, one-shot STEP_1 file entry, work_01, any CLI that
    # imports this adapter) passes through the same hard concurrency ceiling,
    # durable 429 breaker, idempotent batch claim and audit trail.
    gate = get_gate()
    ticket = gate.begin_call(timeout=timeout)
    try:
        with _model_http_opener().open(http_req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except error.HTTPError as exc:
        gate.end_call(
            ticket,
            outcome="rate_limited" if exc.code == 429 else "http_error",
            http_status=exc.code,
            retry_after_seconds=retry_after_from_http_error(exc),
            error_type=type(exc).__name__,
        )
        raise
    except BaseException as exc:
        gate.end_call(ticket, outcome="error", error_type=type(exc).__name__)
        raise
    gate.end_call(ticket, outcome="ok", http_status=200)
    return raw


def _apply_hard_rule_veto(req: TitleMatchModelRequest, result: TitleMatchModelResult) -> TitleMatchModelResult:
    """Deterministic double-insurance: a model SAME can still fail closed.

    Historically validated hard rules (model-code single-sided, multi-pack
    single-sided) veto a SAME verdict with an explicit reason; every other
    verdict stands unchanged and the veto never manufactures a SAME.

    Field policy (P2-3 review): downstream business decisions consume only
    ``match_result`` — ``confidence``/``reason``/``risk_points`` surface as
    evidence text in the audit trail, and ``model_match``/``spec_match``/
    ``brand_match`` have no consumer at all.  The veto therefore only changes
    ``match_result``/``reason``/``risk_points`` and deliberately retains the
    model's own per-field self-assessment and confidence: they document what
    the model claimed before the override, and the appended reason/risk
    marker keeps the evidence trail self-explanatory.
    """
    if result.match_result != "SAME":
        return result
    veto_reason = evaluate_same_hard_rules(req.query_str, req.sku_name)
    if veto_reason is None:
        return result
    return result.model_copy(update={
        "match_result": "NOT_SAME",
        "reason": f"{result.reason};硬规则否决({veto_reason})",
        "risk_points": [*result.risk_points, f"hard-rule veto: {veto_reason}"],
    })


def _apply_substitute_risk_guard(req: TitleMatchModelRequest, result: TitleMatchModelResult) -> TitleMatchModelResult:
    """Shared risk-word guard: substitute wording fails a model SAME closed.

    Prompt rule 7 keeps its "除非标题已明确当前 SKU 就是 query_str 的目标
    型号" escape, verified deterministically here (the standard title's strong
    model codes must be present in the candidate) instead of trusting the word
    list alone.  "适用机型" is not a trigger — prompt rule 7 already treats it
    as normal consumable description.

    The final ``reason`` must match the final verdict: the model's original
    SAME rationale is preserved verbatim as evidence, and the downgrade cause
    is appended so an auditor never reads a SAME justification under a
    MANUAL_REVIEW verdict.
    """
    if result.match_result != "SAME":
        return result
    hit_terms = [term for term in SUBSTITUTE_RISK_TERMS if term in req.sku_name]
    if not hit_terms:
        return result
    if standard_model_codes_present(req.query_str, req.sku_name):
        return result
    downgrade = f"标题含{'/'.join(hit_terms)}风险词，最终降级人工确认"
    original_reason = str(result.reason or "").strip()
    return result.model_copy(update={
        "match_result": "MANUAL_REVIEW",
        "risk_points": [*result.risk_points, f"标题含{'/'.join(hit_terms)}风险词"],
        "reason": f"{original_reason}；{downgrade}" if original_reason else downgrade,
    })


def _apply_shared_post_validation(req: TitleMatchModelRequest, result: TitleMatchModelResult) -> TitleMatchModelResult:
    """One post-validation pipeline for BOTH the single and the batch path.

    Same input plus same model JSON must produce the same final business
    verdict regardless of the calling mode.  Order matters: the hard-rule
    veto runs first (a proven different product is NOT_SAME, a stronger and
    more specific conclusion than a risk-word review); the risk-word guard
    then only sees whatever is still SAME.
    """
    result = _apply_hard_rule_veto(req, result)
    return _apply_substitute_risk_guard(req, result)


#: Provenance marker for the binary-path packaging guard (see
#: :func:`evaluate_binary_contract_guard`).  The guard is deterministic and is
#: not part of the model input, so it never changes the frozen prompt hash or
#: the response contract; it only fails a model SAME closed when the customer
#: requires a packaging quantity and the candidate title does not express it.
BINARY_CONTRACT_GUARD_VERSION = "packaging-guard-v1"


def _apply_binary_contract_guard(
    req: TitleMatchModelRequest, result: TitleMatchModelResult
) -> TitleMatchModelResult:
    """Deterministic packaging veto for the ``attributes_binary_v1`` path.

    The frozen binary instruction already lists 包装规格/销售单位 as mandatory
    identity evidence, but the binary call historically had no legacy
    post-validation hook, so a model SAME could ignore packaging entirely.
    This applies exactly the frozen clause (never the legacy R1/substitute
    guards): a SAME verdict is downgraded to NOT_SAME when the customer side
    requires a packaging quantity and the candidate title does not express it.
    Every non-SAME verdict stands unchanged and the guard never manufactures a
    SAME.
    """
    if result.match_result != "SAME":
        return result
    veto_reason = evaluate_binary_contract_guard(
        req.query_str, req.sku_name, req.customer_attributes
    )
    if veto_reason is None:
        return result.model_copy(update={"binary_guard_version": BINARY_CONTRACT_GUARD_VERSION})
    return result.model_copy(update={
        "match_result": "NOT_SAME",
        "reason": f"{result.reason};包装规格硬规则否决({veto_reason})",
        "risk_points": [*result.risk_points, f"binary-contract guard: {veto_reason}"],
        "binary_guard_version": BINARY_CONTRACT_GUARD_VERSION,
    })


class ModelConfigurationError(RuntimeError):
    """The binary policy cannot build a request (technical, never NOT_SAME).

    Raised instead of returning a ``MODEL_UNAVAILABLE`` business result: under
    the new policy a missing model configuration is a technical failure that
    must stay FAILED/retryable-or-terminal, never a successful third label.
    """


# ---------------------------------------------------------------------------
# attributes_binary_v1: frozen short prompt + strict two-label protocol
# ---------------------------------------------------------------------------
#: Cache/provenance identity of the new policy's prompt and result contract.
BINARY_PROMPT_VERSION = BINARY_PROMPT_HASH
BINARY_SCHEMA_VERSION = "sha256:" + hashlib.sha256(
    json.dumps(
        {
            "predicate": "same_product_binary_json",
            "response_protocol": BINARY_RESPONSE_PROTOCOL_VERSION,
            "instruction_sha256": BINARY_INSTRUCTION_SHA256,
            "labels": sorted(BINARY_OUTPUT_LABELS),
            "required_fields": list(BINARY_REQUIRED_FIELDS),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
).hexdigest()


def build_binary_prompt(req: TitleMatchModelRequest) -> str:
    """The frozen ``attributes_binary_v1`` prompt for one candidate.

    Byte-for-byte the payload of the final 366-row live run: the frozen
    instruction, a newline, then the compact JSON with the program-grouped
    attributes.  Never appends the legacy long rules, examples or upstream
    match fields.
    """
    return build_binary_prompt_text(req.query_str, req.sku_name, req.customer_attributes)


def parse_binary_result(data: dict, raw_response: str = "") -> TitleMatchModelResult:
    """Map the two allowed labels to ``SAME``/``NOT_SAME`` or fail closed.

    Anything outside the frozen protocol - a missing field, a blank reason,
    ``无法确认``, an unknown label - raises :class:`ModelResponseContractError`
    so the caller treats it as a *technical* failure.  It is never coerced to
    ``NOT_SAME`` and never becomes ``MANUAL_REVIEW``.

    Provider-noise keys beyond the two contract fields are ignored (the
    business contract is the label plus the reason); the model's own
    confidence is not invented and stays at the documented unknown default.
    """
    if not isinstance(data, dict):
        raise ModelResponseContractError("binary model response must be a JSON object")
    for field in BINARY_REQUIRED_FIELDS:
        if field not in data:
            raise ModelResponseContractError(f"binary model response is missing {field!r}")
    label = data["是否同款"]
    reason = data["原因"]
    if not isinstance(label, str):
        raise ModelResponseContractError("binary model response label must be a string")
    normalised = label.strip()
    if normalised not in BINARY_OUTPUT_LABELS:
        raise ModelResponseContractError(
            "binary model response label must be exactly 是同款 or 不是同款"
        )
    if not isinstance(reason, str) or not reason.strip():
        raise ModelResponseContractError("binary model response needs a nonempty 原因")
    return TitleMatchModelResult(
        match_result=BINARY_OUTPUT_LABELS[normalised],
        confidence=0.0,
        model_match="unknown",
        reason=reason.strip(),
        raw_response=raw_response,
    )


def _parse_binary_response(raw: str) -> TitleMatchModelResult:
    data = _decode_model_json(raw)
    if "choices" in data:
        data = _decode_model_choices(data)
    return parse_binary_result(data, raw)


def _binary_model_payload(req: TitleMatchModelRequest, model_name: str) -> dict:
    return {
        "model": model_name,
        "messages": [{"role": "user", "content": build_binary_prompt(req)}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }


def _binary_timeout_seconds(timeout_seconds: float | None, remaining_seconds: float) -> float:
    """min(configured 180s ceiling, caller value, remaining budget)."""
    configured = MAX_REQUEST_TIMEOUT_SECONDS if timeout_seconds is None else float(timeout_seconds)
    if not math.isfinite(configured) or configured <= 0:
        configured = MAX_REQUEST_TIMEOUT_SECONDS
    return max(0.0, min(configured, MAX_REQUEST_TIMEOUT_SECONDS, remaining_seconds))


def _call_binary_title_match_model(
    req: TitleMatchModelRequest,
    timeout_seconds: float | None = None,
    *,
    max_attempts: int | None = None,
    max_elapsed_seconds: float | None = None,
) -> TitleMatchModelResult:
    """One candidate per HTTP request under the frozen binary contract.

    Deliberate differences from the calibrated legacy path: a missing model
    configuration raises instead of returning a business label, and the
    response is parsed by :func:`parse_binary_result` only - no
    ``MANUAL_REVIEW`` downgrade, no ``is_same`` coercion, no hard-rule veto,
    no substitute-risk guard.
    """
    model_env = _model_env()
    if model_env is None:
        raise ModelConfigurationError(
            "TITLE_MATCH_MODEL_API_KEY 或 TITLE_MATCH_MODEL_BASE_URL 未配置"
        )
    _api_key, _base_url, model_name = model_env
    payload = _binary_model_payload(req, model_name)
    # Exactly one HTTP request per scheduled attempt unless a caller explicitly
    # asks for more (audit fix 3).  The durable scheduler owns the total budget.
    attempts = 1 if max_attempts is None else max(1, int(max_attempts))

    def _call_and_parse(effective_timeout_seconds: float) -> TitleMatchModelResult:
        deadline = time.monotonic() + effective_timeout_seconds
        raw = _post_model_payload(payload, timeout_seconds=effective_timeout_seconds)
        if time.monotonic() > deadline:
            # A response that arrives after its granted deadline is a technical
            # failure even if the transport returned it happily.
            raise TimeoutError("binary model response arrived after its deadline")
        request_sha = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()
        parsed = _parse_binary_response(raw).model_copy(update={"request_sha256": request_sha})
        return _apply_binary_contract_guard(req, parsed)

    return _retry_model_call(
        "binary title match model call",
        lambda remaining_seconds: _call_and_parse(
            _binary_timeout_seconds(timeout_seconds, remaining_seconds)
        ),
        max_attempts=attempts,
        max_elapsed_seconds=max_elapsed_seconds,
    )


def _call_binary_title_match_model_batch(
    requests: list[TitleMatchModelRequest],
    timeout_seconds: float | None = None,
    *,
    max_attempts: int | None = None,
    max_elapsed_seconds: float | None = None,
) -> dict[int, TitleMatchModelResult]:
    """Send one short request per candidate and keep the caller's indexes.

    The formal batch size is 1, so the scheduler's bounded worker pool - not
    this function - provides concurrency.  A shared elapsed deadline keeps the
    documented ``min(180s, tick budget, remaining input budget)`` per call from
    multiplying into ``N x 180s``.
    """
    if not requests:
        return {}
    started = time.monotonic()
    elapsed_limit = (
        _model_retry_elapsed_limit_seconds()
        if max_elapsed_seconds is None
        else float(max_elapsed_seconds)
    )
    if not math.isfinite(elapsed_limit) or elapsed_limit <= 0:
        elapsed_limit = DEFAULT_MODEL_MAX_ELAPSED_SECONDS
    elapsed_limit = min(elapsed_limit, MAX_REQUEST_TIMEOUT_SECONDS * DEFAULT_MODEL_MAX_ATTEMPTS)
    attempts = 1 if max_attempts is None else max(1, int(max_attempts))
    results: dict[int, TitleMatchModelResult] = {}
    for index, req in enumerate(requests):
        remaining = elapsed_limit - (time.monotonic() - started)
        if remaining <= 0:
            raise ModelCallRetryExhaustedError("binary logical batch", index, elapsed_limit, None)
        results[index] = _call_binary_title_match_model(
            req,
            timeout_seconds=timeout_seconds,
            max_attempts=attempts,
            max_elapsed_seconds=remaining,
        )
    return results


def _legacy_call_title_match_model(
    req: TitleMatchModelRequest,
    timeout_seconds: float | None = None,
    *,
    max_attempts: int | None = None,
    max_elapsed_seconds: float | None = None,
) -> TitleMatchModelResult:
    model_env = _model_env()
    if model_env is None:
        return _unavailable("TITLE_MATCH_MODEL_API_KEY 或 TITLE_MATCH_MODEL_BASE_URL 未配置")
    _api_key, _base_url, model_name = model_env

    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": _build_prompt(req)}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    def _call_and_parse(effective_timeout_seconds: float) -> TitleMatchModelResult:
        raw = _post_model_payload(payload, timeout_seconds=effective_timeout_seconds)
        return _apply_shared_post_validation(req, _parse_model_response(raw, req.sku_name))

    return _retry_model_call(
        "single title match model call",
        lambda remaining_seconds: _call_and_parse(
            _clamp_model_timeout(timeout_seconds, remaining_seconds)
        ),
        max_attempts=max_attempts,
        max_elapsed_seconds=max_elapsed_seconds,
    )


def _legacy_call_title_match_model_batch(
    requests: list[TitleMatchModelRequest],
    timeout_seconds: float | None = None,
    *,
    max_attempts: int | None = None,
    max_elapsed_seconds: float | None = None,
) -> dict[int, TitleMatchModelResult]:
    model_env = _model_env()
    if model_env is None:
        return {
            index: _unavailable("TITLE_MATCH_MODEL_API_KEY 或 TITLE_MATCH_MODEL_BASE_URL 未配置")
            for index in range(len(requests))
        }
    _api_key, _base_url, model_name = model_env
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": _build_batch_prompt(requests)}],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    def _call_and_parse_batch(effective_timeout_seconds: float) -> dict[int, TitleMatchModelResult]:
        raw = _post_model_payload(payload, timeout_seconds=effective_timeout_seconds)
        parsed = _parse_batch_model_response(raw, len(requests))
        missing_indexes = [index for index in range(len(requests)) if index not in parsed]
        if missing_indexes:
            raise ModelResponseContractError(f"批量模型响应缺少结果 indexes={missing_indexes}")
        return {
            index: _apply_shared_post_validation(requests[index], result)
            for index, result in parsed.items()
        }

    return _retry_model_call(
        "batch title match model call",
        lambda remaining_seconds: _call_and_parse_batch(
            _clamp_model_timeout(timeout_seconds, remaining_seconds)
        ),
        max_attempts=max_attempts,
        max_elapsed_seconds=max_elapsed_seconds,
    )


def _decode_calibrated_json(raw: str) -> dict:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ModelResponseContractError("Duplicate calibrated JSON field")
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=unique_object)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ModelResponseContractError("Calibrated response is not valid JSON") from exc
    if not isinstance(value, dict):
        raise ModelResponseContractError("Calibrated response must be a JSON object")
    return value


def _parse_calibrated_response(raw: str, req: TitleMatchModelRequest) -> dict:
    envelope = _decode_calibrated_json(raw)
    if envelope.get("model") != CALIBRATED_MODEL:
        raise CalibrationConfigurationError("Provider returned an unexpected model identity")
    choices = envelope.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise ModelResponseContractError("Calibrated response requires one provider choice")
    try:
        content = choices[0]["message"]["content"]
    except (KeyError, TypeError) as exc:
        raise ModelResponseContractError("Calibrated response has no message content") from exc
    data = _decode_calibrated_json(content)
    if set(data) != {"results"} or not isinstance(data["results"], list) or len(data["results"]) != 1:
        raise ModelResponseContractError("Calibrated response requires exactly one results entry")
    try:
        return validate_calibrated_result(data["results"][0], req.query_str, req.sku_name, index=0)
    except CalibrationContractError as exc:
        raise ModelResponseContractError("Calibrated binary output contract was violated") from exc


def call_title_match_model(
    req: TitleMatchModelRequest,
    timeout_seconds: float | None = None,
    *,
    max_attempts: int | None = None,
    max_elapsed_seconds: float | None = None,
) -> TitleMatchModelResult:
    """Production binary calibration; never fall back to legacy title vetoes."""
    if req.uses_binary_policy:
        return _call_binary_title_match_model(
            req,
            timeout_seconds,
            max_attempts=max_attempts,
            max_elapsed_seconds=max_elapsed_seconds,
        )
    model_env = _model_env()
    if model_env is None:
        raise CalibrationConfigurationError("Title model credentials are not configured")
    _api_key, _base_url, model_name = model_env
    if model_name != CALIBRATED_MODEL:
        raise CalibrationConfigurationError("Only the configured existing Seed model is permitted")
    payload = build_calibrated_payload(req.query_str, req.sku_name, index=0, model_name=model_name)
    request_sha = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()

    def call_and_parse(remaining_seconds: float) -> TitleMatchModelResult:
        response = _post_model_payload(payload, timeout_seconds=_clamp_model_timeout(timeout_seconds, remaining_seconds))
        data = _parse_calibrated_response(response, req)
        note = data["quantity_note"]
        return TitleMatchModelResult(
            match_result=data["match_result"],
            reason=data["reason"],
            conflicts=data["conflicts"],
            missing_fields=data["missing_fields"],
            quantity_note=note,
            risk_points=[note] if note else [],
            raw_response=response,
            request_sha256=request_sha,
            calibration_version=TITLE_MATCH_PROMPT_VERSION,
        )

    return _retry_model_call(
        "calibrated binary title match model call",
        call_and_parse,
        max_attempts=max_attempts,
        max_elapsed_seconds=max_elapsed_seconds,
    )


def call_title_match_model_batch(
    requests: list[TitleMatchModelRequest],
    timeout_seconds: float | None = None,
    *,
    max_attempts: int | None = None,
    max_elapsed_seconds: float | None = None,
) -> dict[int, TitleMatchModelResult]:
    """Keep caller indexes while sending one target per actual HTTP request."""
    binary_indexes = [index for index, item in enumerate(requests) if item.uses_binary_policy]
    if binary_indexes:
        if len(binary_indexes) != len(requests):
            raise ValueError(
                "cannot mix attributes_binary_v1 and legacy requests in one batch"
            )
        return _call_binary_title_match_model_batch(
            requests,
            timeout_seconds,
            max_attempts=max_attempts,
            max_elapsed_seconds=max_elapsed_seconds,
        )
    if not requests:
        return {}
    started = time.monotonic()
    elapsed_limit = _model_retry_elapsed_limit_seconds() if max_elapsed_seconds is None else float(max_elapsed_seconds)
    if not math.isfinite(elapsed_limit) or elapsed_limit <= 0:
        elapsed_limit = DEFAULT_MODEL_MAX_ELAPSED_SECONDS
    elapsed_limit = min(elapsed_limit, DEFAULT_MODEL_MAX_ELAPSED_SECONDS)
    results = {}
    for index, req in enumerate(requests):
        remaining = elapsed_limit - (time.monotonic() - started)
        if remaining <= 0:
            raise ModelCallRetryExhaustedError("calibrated binary logical batch", 0, elapsed_limit, None)
        results[index] = call_title_match_model(
            req, timeout_seconds=timeout_seconds, max_attempts=max_attempts, max_elapsed_seconds=remaining,
        )
    return results
