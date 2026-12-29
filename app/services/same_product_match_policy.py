"""Non-secret policy for the STEP-1 ``attributes_binary_v1`` same-product model.

This module owns everything that decides *whether* and *how* the short
attributes binary prompt runs: the switch, the effective business date, the
bounded run parameters, the frozen prompt/response contract, and the durable
per-run contract pin.

Nothing secret is read or stored here.  Model credentials stay in
``data/model.env`` and are only read by the runtime model worker; the policy,
the pinned contract and every log line carry at most the model *identifier*.

Selection is deliberately fail-closed (方案 §4/§5.1):

* missing config file  -> ``legacy`` (no behaviour change);
* config present but invalid, or ``enabled`` without an exact effective date
  -> :class:`SameProductPolicyError`; never a silent legacy switch;
* an existing run wins: a pinned contract is authoritative, an existing run
  without a pin is frozen to ``legacy``, and only a run created by this
  invocation on/after the effective date may select the new policy.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.services.customer_match_attributes import (
    ATTRIBUTE_RULE_VERSION,
    customer_attribute_cache_key,
    group_customer_attributes,
)

logger = logging.getLogger(__name__)

POLICY_CONFIG_RELATIVE_PATH = "config/same_product_match.json"
POLICY_CONFIG_SCHEMA_VERSION = 1

LEGACY_POLICY_VERSION = "legacy"
BINARY_POLICY_VERSION = "attributes_binary_v1"
BINARY_RESPONSE_PROTOCOL_VERSION = "binary-json-object-v1"
CONTRACT_METRIC_KEY = "matching_contract"

# Frozen bounds (方案 §5.3).  They are the hard ceiling; the config may only
# choose values inside them, so a typo can never turn into an unbounded wait.
# ``MAX_CONCURRENCY`` is ALSO the single code-wide model concurrency hard
# ceiling: every model entry point (incremental tick, recover-model, one-shot
# STEP_1 file entry, work_01) obtains its effective bound from
# ``app.services.model_execution_gate.HARD_MODEL_MAX_CONCURRENCY``, which aliases
# this constant.  A policy/config file value above it is rejected at load time.
#
# Provenance (Issue #55): the deployed production tree (commit 380ec48) ran
# ``MAX_CONCURRENCY = 256`` with ``config/same_product_match.json`` at 256.  The
# "one-shot audit remediation" commit ca1f8f7 lowered it to 12 and a4eb8c7 then
# enforced 12 at construction time, so C>12 became inexpressible.  No commit ever
# recorded a Provider quota, RPM/TPM contract or 429 measurement that justifies
# 12; the only cited "evidence" was the lab's own projection file.  256 is
# therefore restored as the *candidate maximum*, not as an assertion that a
# Provider sustains it: the effective value is additionally clamped by the
# optional Provider quota (``TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY``) and by
# the durable 429 breaker.  12 is no longer a code-level ceiling anywhere.
MAX_REQUEST_TIMEOUT_SECONDS = 180
MAX_CONCURRENCY = 256
MAX_ATTEMPTS = 3
MAX_ELAPSED_SECONDS = 300
BINARY_BATCH_SIZE = 1

# Defaults used when the config omits an optional bounded parameter.
DEFAULT_REQUEST_TIMEOUT_SECONDS = 180
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MAX_ELAPSED_SECONDS = 300
DEFAULT_NOT_SAME_FILL_COLOR = "FFEB9C"
DEFAULT_HIGHLIGHT_NOT_SAME = True
#: The marking is display-only and must never repaint the F column (互联网标题)
#: or any other column: the approval scripts read that cell's fill.  Only the
#: verdict/reason columns are painted, so the layout and F colours are preserved.
DEFAULT_HIGHLIGHT_SCOPE = "cell"

#: Fill colours already reserved by the controlled approval boundary
#: (``scripts/reject_saas_audit_excel.py`` and ``approve_saas_audit_excel.py``
#: read the 互联网标题 cell).  A NOT_SAME highlight must never reuse them:
#: painting them would silently change which rows are auto-approvable or
#: auto-rejectable, which is a separate authorization.
RESERVED_APPROVAL_FILL_COLORS = frozenset({"FFFFC7CE", "FFFFFF00"})

HIGHLIGHT_SCOPES = frozenset({"cell"})

# ---------------------------------------------------------------------------
# Frozen prompt (方案 §3).  Byte-for-byte the instruction used by the final
# 366-row live run; verified by SHA-256 so drift is impossible to ship.
# ---------------------------------------------------------------------------
# The literal below is emitted from
# E:\CodexData\temp\cnnc_history_same_product_20261119_20_20261123_01\model_scope.json
# ("instruction") without any edit; tests compare the digest against the
# recorded one.
_BINARY_INSTRUCTION = """根据中核属性与互联网标题判断同款，只输出是同款或不是同款。优先核对品牌、名称、型号、包装规格、销售单位，其余规格辅助判断。允许名称别称和细化：移动硬盘是泛称，未明确机械时，不得推断为机械硬盘，也不得据此否定移动固态硬盘。主品牌一致时，不因括号子系列不同单独判否。目标系列名完整出现在更完整型号中可以匹配，如闪电鲨与闪电鲨LS100；不同确切型号不能当别称。只用互联网标题实际信息核对，不得把中核属性复制当作商城证据。普通辅助参数未写不单独判否；中核明确要求且决定商品身份或规格的关键型号、容量、尺寸、功率、电压、量程、包装数量等，标题缺失或冲突直接判不是同款。包装与销售单位看实际数量和计价口径，普通单件单位别称不单独判否。判断前先逐字核对中核的包装规格、销售单位与互联网标题里的实际计价单位、包装数量和规格写法：中核写明包装数量（例如100片/盒）或按盒、套、箱销售，而标题只按片、个计价或完全没有体现该数量时，属于计价口径冲突或关键包装数量缺失，判不是同款并在原因里写明盒与片、数量与计价口径的冲突；标题写了相同包装数量和相同计价口径时，不因单位别称判否。不得无法确认；关键证据不足判不是同款并指出缺项。只返回JSON：{"是否同款":"是同款/不是同款","原因":"一句话"}。互联网商品标题为空时，判不是同款，原因写缺少互联网标题及关键证据。"""

#: Digest of the frozen instruction exactly as recorded by the live run.
BINARY_INSTRUCTION_SHA256 = "83b24afa7da24e620d5fdb8d8a9b032348d9bf5d683bfb3faca07f371deef6ab"

#: Human-readable contract tag; the prompt hash below is the real identity.
BINARY_PROMPT_CONTRACT_TAG = "attributes_binary_v1+packaging-unit-priority-v2"

#: Serialization contract of the compact JSON that follows the instruction.
#: ``技术身份`` first, then ``包装与销售配置`` (so packaging quantity and sales unit
#: are presented before the long technical spec list), then ``技术规格``.
#: Changing this string changes the prompt hash and therefore the contract.
_BINARY_PROMPT_SERIALIZATION = (
    'JSON:{"中核商品":{"标题":<query_str>,"属性":{"技术身份":[...],'
    '"包装与销售配置":[...],"技术规格":[...]}},"商城商品":{"标题":<sku_name>}} '
    'ensure_ascii=False separators=(",",":")'
)

BINARY_PROMPT_HASH = "sha256:" + hashlib.sha256(
    (_BINARY_INSTRUCTION + "\n" + _BINARY_PROMPT_SERIALIZATION).encode("utf-8")
).hexdigest()

BINARY_OUTPUT_LABELS = {"是同款": "SAME", "不是同款": "NOT_SAME"}
BINARY_REQUIRED_FIELDS = ("是否同款", "原因")


class SameProductPolicyError(RuntimeError):
    """The matching policy configuration is unusable; never silently legacy."""


class SameProductContractDriftError(SameProductPolicyError):
    """A pinned batch contract disagrees with the policy being applied."""


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class NotSameHighlight:
    """Presentation-only marking of model ``NOT_SAME`` rows in the final table.

    ``fill_color`` is validated against :data:`RESERVED_APPROVAL_FILL_COLORS`
    when the policy is loaded, so this marking can never change the controlled
    reject/approve boundary.  It is deliberately not part of the business
    contract hash: changing the colour never changes a verdict.
    """

    fill_color: str = DEFAULT_NOT_SAME_FILL_COLOR
    scope: str = DEFAULT_HIGHLIGHT_SCOPE


@dataclass(frozen=True)
class SameProductPolicy:
    """One resolved policy view: version, switch state, bounds and contract.

    ``model_name`` participates in :attr:`contract_hash`; a policy loaded from
    disk is unbound (``model_name=""``) and orchestration binds the configured
    model through :meth:`with_model` before the contract is pinned.
    """

    policy_version: str = LEGACY_POLICY_VERSION
    enabled: bool = False
    effective_business_date: str | None = None
    selected: bool = False
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    batch_size: int = BINARY_BATCH_SIZE
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    max_elapsed_seconds: float = DEFAULT_MAX_ELAPSED_SECONDS
    model_name: str = ""
    config_sha256: str = ""
    pinned_contract: Mapping[str, Any] | None = None
    highlight_not_same: bool = False
    not_same_fill_color: str = DEFAULT_NOT_SAME_FILL_COLOR
    highlight_scope: str = DEFAULT_HIGHLIGHT_SCOPE
    #: Where this policy view came from: a config path, or ``MISSING:<path>``
    #: / ``builtin`` when the config file was absent (explicit degraded mode).
    config_source: str = "builtin"
    #: True only when the config file was absent and the built-in legacy policy
    #: is standing in for it.  Degradation is always logged by the loader.
    degraded: bool = False
    degraded_reason: str = ""

    def __post_init__(self) -> None:
        """Enforce the frozen bounds on *every* construction path.

        The config loader already validates the JSON file, but a caller could
        previously instantiate (or ``dataclasses.replace``) this policy with
        ``max_concurrency=256`` and hand it straight to the engine, bypassing
        the loader.  The capacity lab did exactly that.  Keeping the invariant
        on the dataclass makes the hard ceiling independent of the caller.
        """
        if isinstance(self.max_concurrency, bool) or not isinstance(self.max_concurrency, int):
            raise SameProductPolicyError("max_concurrency must be an integer")
        if not 1 <= self.max_concurrency <= MAX_CONCURRENCY:
            raise SameProductPolicyError(
                f"max_concurrency must be within 1..{MAX_CONCURRENCY} "
                f"(got {self.max_concurrency}); the code hard ceiling is not configurable"
            )
        if (
            isinstance(self.request_timeout_seconds, bool)
            or not isinstance(self.request_timeout_seconds, (int, float))
            or not 0 < float(self.request_timeout_seconds) <= MAX_REQUEST_TIMEOUT_SECONDS
        ):
            raise SameProductPolicyError(
                f"request_timeout_seconds must be within 0..{MAX_REQUEST_TIMEOUT_SECONDS}"
            )
        if self.batch_size != BINARY_BATCH_SIZE:
            raise SameProductPolicyError(
                f"batch_size must be {BINARY_BATCH_SIZE} (one candidate per request)"
            )
        if (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or not 1 <= self.max_attempts <= MAX_ATTEMPTS
        ):
            raise SameProductPolicyError(f"max_attempts must be within 1..{MAX_ATTEMPTS}")
        if (
            isinstance(self.max_elapsed_seconds, bool)
            or not isinstance(self.max_elapsed_seconds, (int, float))
            or not 0 < float(self.max_elapsed_seconds) <= MAX_ELAPSED_SECONDS
        ):
            raise SameProductPolicyError(
                f"max_elapsed_seconds must be within 0..{MAX_ELAPSED_SECONDS}"
            )

    # -- identity ---------------------------------------------------------
    @property
    def is_binary(self) -> bool:
        """True only when the new policy is actually effective for this run.

        A disabled switch or a business day before the effective date is
        ``legacy`` in every downstream decision (pin, cache key, model path),
        even though the configured version is understood.
        """
        return self.policy_version == BINARY_POLICY_VERSION and self.selected

    @property
    def is_legacy(self) -> bool:
        return not self.is_binary

    @property
    def contract_hash(self) -> str:
        """Business contract identity: policy, model, prompt, protocol, attributes.

        Tuning values (timeouts, concurrency, batch size, attempts) are
        deliberately excluded: they change *how long* the same input waits,
        never *what* is asked or accepted.
        """
        if self.is_legacy:
            return LEGACY_POLICY_VERSION
        return "sha256:" + _sha256(
            _canonical_json(
                {
                    "policy_version": self.policy_version,
                    "model": self.model_name,
                    "prompt_hash": BINARY_PROMPT_HASH,
                    "response_protocol": BINARY_RESPONSE_PROTOCOL_VERSION,
                    "attribute_rule_version": ATTRIBUTE_RULE_VERSION,
                }
            )
        )

    # -- derivation -------------------------------------------------------
    def with_model(self, model_name: str) -> "SameProductPolicy":
        return replace(self, model_name=str(model_name or "").strip())

    def with_pinned_contract(self, contract: Mapping[str, Any]) -> "SameProductPolicy":
        return replace(self, pinned_contract=dict(contract))

    def with_selected(self, selected: bool) -> "SameProductPolicy":
        """Force the effective-date decision (a pinned contract is authoritative)."""
        return replace(self, selected=bool(selected))

    def as_contract(self) -> dict[str, Any]:
        """The durable contract document written by the pin."""
        return {
            "policy_version": BINARY_POLICY_VERSION if self.is_binary else LEGACY_POLICY_VERSION,
            "contract_hash": self.contract_hash,
            "prompt_hash": BINARY_PROMPT_HASH if self.is_binary else "",
            "response_protocol": (
                BINARY_RESPONSE_PROTOCOL_VERSION if self.is_binary else LEGACY_POLICY_VERSION
            ),
            "attribute_rule_version": ATTRIBUTE_RULE_VERSION,
            "model_name": self.model_name,
            "effective_business_date": self.effective_business_date,
            "config_sha256": self.config_sha256,
        }

    @property
    def not_same_highlight(self) -> NotSameHighlight | None:
        """Presentation marking for this run, or ``None`` when not applicable."""
        if not (self.is_binary and self.selected and self.highlight_not_same):
            return None
        return NotSameHighlight(
            fill_color=self.not_same_fill_color, scope=self.highlight_scope
        )

    def effective_summary(self) -> dict[str, Any]:
        """Auditable snapshot of the *effective* policy values and their source.

        Used by evidence writers and config-governance tests: a degraded view
        must never be indistinguishable from a config-backed one.
        """
        return {
            "config_source": self.config_source,
            "config_sha256": self.config_sha256,
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "policy_version": self.policy_version,
            "enabled": self.enabled,
            "effective_business_date": self.effective_business_date,
            "selected": self.selected,
            "is_binary": self.is_binary,
            "max_concurrency": self.max_concurrency,
            "batch_size": self.batch_size,
            "max_attempts": self.max_attempts,
            "max_elapsed_seconds": self.max_elapsed_seconds,
            "request_timeout_seconds": self.request_timeout_seconds,
            "model_name": self.model_name,
        }


#: The default (no config file, nothing enabled) policy.  Immutable and shared.
LEGACY_POLICY = SameProductPolicy()


def policy_concurrency_bound(policy: SameProductPolicy) -> int | None:
    """The pinned model-concurrency bound for a binary policy.

    Returns ``None`` for the legacy policy (no model-concurrency override).
    Binary policies may only pick a value at or below the code hard ceiling;
    this is the single place both the tick engine and the startup log read it
    from, so the two can never disagree.
    """
    if not policy.is_binary:
        return None
    return min(int(policy.max_concurrency), MAX_CONCURRENCY)


def _require_mapping(document: Any) -> Mapping[str, Any]:
    if not isinstance(document, Mapping):
        raise SameProductPolicyError("same-product policy config must be a JSON object")
    return document


def _require_bool(document: Mapping[str, Any], key: str) -> bool:
    if key not in document:
        raise SameProductPolicyError(f"same-product policy config is missing {key!r}")
    value = document[key]
    if not isinstance(value, bool):
        raise SameProductPolicyError(f"same-product policy config {key!r} must be a JSON boolean")
    return value


def _number(document: Mapping[str, Any], key: str, *, default: float) -> float:
    if key not in document or document[key] is None:
        return default
    value = document[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SameProductPolicyError(f"same-product policy config {key!r} must be a number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise SameProductPolicyError(f"same-product policy config {key!r} must be finite and positive")
    return number


def _integer(document: Mapping[str, Any], key: str, *, default: int) -> int:
    if key not in document or document[key] is None:
        return default
    value = document[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise SameProductPolicyError(f"same-product policy config {key!r} must be an integer")
    if value <= 0:
        raise SameProductPolicyError(f"same-product policy config {key!r} must be positive")
    return value


def _bounded(name: str, value: float, maximum: float) -> float:
    if value > maximum:
        raise SameProductPolicyError(
            f"same-product policy config {name!r} must not exceed the frozen bound {maximum:g}"
        )
    return value


def _business_date(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SameProductPolicyError(f"same-product policy config {field!r} must be YYYY-MM-DD")
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError as exc:
        raise SameProductPolicyError(
            f"same-product policy config {field!r} must be an exact YYYY-MM-DD date"
        ) from exc


def _normalise_color(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or len(value.strip()) != 6:
        raise SameProductPolicyError(f"same-product policy config {field!r} must be a 6-hex RGB colour")
    color = value.strip().upper()
    try:
        int(color, 16)
    except ValueError as exc:
        raise SameProductPolicyError(
            f"same-product policy config {field!r} must be a 6-hex RGB colour"
        ) from exc
    if f"FF{color}" in RESERVED_APPROVAL_FILL_COLORS:
        raise SameProductPolicyError(
            f"same-product policy config {field!r} must not reuse the approval fill FF{color}; "
            "that colour decides the controlled reject/approve boundary"
        )
    return color


def load_same_product_policy(repo_root: Path | str, business_date: str) -> SameProductPolicy:
    """Load the policy for ``business_date``.

    A **missing config file is an explicit degraded mode**, never a silent
    ``LEGACY_POLICY`` identity swap: the returned policy carries
    ``degraded=True`` / ``degraded_reason`` / ``config_source`` and the loader
    logs one WARNING with the missing path.  Every present-but-invalid field
    raises :class:`SameProductPolicyError` naming the config path.
    ``selected`` only states the *date* decision; the run-existence rules are
    applied by :func:`resolve_run_policy`.
    """
    root = Path(repo_root)
    day = _business_date(business_date, field="business_date")
    path = root / POLICY_CONFIG_RELATIVE_PATH
    if not path.is_file():
        reason = (
            f"same-product policy config missing at {path}; "
            "effective policy=legacy (explicit degraded mode)"
        )
        logger.warning(reason)
        return replace(
            LEGACY_POLICY,
            config_source=f"MISSING:{path}",
            degraded=True,
            degraded_reason=reason,
        )
    try:
        return _load_same_product_policy_from_path(root, day, path)
    except SameProductPolicyError as exc:
        raise SameProductPolicyError(f"{path}: {exc}") from exc


def _load_same_product_policy_from_path(
    root: Path, day: str, path: Path
) -> SameProductPolicy:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SameProductPolicyError("same-product policy config is unreadable") from exc
    try:
        document = _require_mapping(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SameProductPolicyError("same-product policy config is not valid UTF-8 JSON") from exc

    schema_version = document.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != POLICY_CONFIG_SCHEMA_VERSION:
        raise SameProductPolicyError(
            f"same-product policy config schema_version must be {POLICY_CONFIG_SCHEMA_VERSION}"
        )

    policy_version = document.get("policy_version", BINARY_POLICY_VERSION)
    if policy_version != BINARY_POLICY_VERSION:
        raise SameProductPolicyError(
            f"same-product policy config policy_version must be {BINARY_POLICY_VERSION!r}"
        )
    enabled = _require_bool(document, "enabled")

    effective_raw = document.get("effective_business_date")
    effective: str | None
    if effective_raw is None:
        effective = None
    else:
        effective = _business_date(effective_raw, field="effective_business_date")
    if enabled and effective is None:
        raise SameProductPolicyError(
            "same-product policy config is enabled but effective_business_date is null"
        )

    request_timeout = _bounded(
        "request_timeout_seconds",
        _number(document, "request_timeout_seconds", default=DEFAULT_REQUEST_TIMEOUT_SECONDS),
        MAX_REQUEST_TIMEOUT_SECONDS,
    )
    max_concurrency = int(
        _bounded(
            "max_concurrency",
            _integer(document, "max_concurrency", default=DEFAULT_MAX_CONCURRENCY),
            MAX_CONCURRENCY,
        )
    )
    batch_size = _integer(document, "batch_size", default=BINARY_BATCH_SIZE)
    if batch_size != BINARY_BATCH_SIZE:
        raise SameProductPolicyError(
            "same-product policy config batch_size must be 1 (one candidate per request)"
        )
    max_attempts = int(
        _bounded(
            "max_attempts",
            _integer(document, "max_attempts", default=DEFAULT_MAX_ATTEMPTS),
            MAX_ATTEMPTS,
        )
    )
    max_elapsed = _bounded(
        "max_elapsed_seconds",
        _number(document, "max_elapsed_seconds", default=DEFAULT_MAX_ELAPSED_SECONDS),
        MAX_ELAPSED_SECONDS,
    )

    highlight_not_same = document.get("highlight_not_same", DEFAULT_HIGHLIGHT_NOT_SAME)
    if not isinstance(highlight_not_same, bool):
        raise SameProductPolicyError(
            "same-product policy config 'highlight_not_same' must be a JSON boolean"
        )
    highlight_scope = document.get("highlight_scope", DEFAULT_HIGHLIGHT_SCOPE)
    if highlight_scope not in HIGHLIGHT_SCOPES:
        raise SameProductPolicyError(
            "same-product policy config 'highlight_scope' must be one of "
            f"{sorted(HIGHLIGHT_SCOPES)}"
        )
    fill_color = _normalise_color(
        document.get("not_same_fill_color", DEFAULT_NOT_SAME_FILL_COLOR),
        field="not_same_fill_color",
    )

    selected = bool(enabled and effective is not None and day >= effective)
    return SameProductPolicy(
        policy_version=policy_version,
        enabled=enabled,
        effective_business_date=effective,
        selected=selected,
        request_timeout_seconds=request_timeout,
        max_concurrency=max_concurrency,
        batch_size=batch_size,
        max_attempts=max_attempts,
        max_elapsed_seconds=max_elapsed,
        config_sha256=_sha256(raw.decode("utf-8")),
        highlight_not_same=highlight_not_same,
        not_same_fill_color=fill_color,
        highlight_scope=highlight_scope,
        config_source=str(path),
        degraded=False,
    )


def run_metrics(run: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a run's metrics mapping from either raw-row or decoded shape."""
    if not run:
        return {}
    decoded = run.get("metrics")
    if isinstance(decoded, Mapping):
        return dict(decoded)
    raw = run.get("metrics_json")
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def pinned_contract(run: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Return the pinned matching contract of a run, if any."""
    contract = run_metrics(run).get(CONTRACT_METRIC_KEY)
    return dict(contract) if isinstance(contract, Mapping) else None


def resolve_run_policy(
    policy: SameProductPolicy,
    run: Mapping[str, Any] | None,
    *,
    created_in_this_invocation: bool,
) -> SameProductPolicy:
    """Apply the fixed selection order of 方案 §5.1.

    1. an existing pinned contract is authoritative (and drift fails closed);
    2. an existing run without a pin is frozen to ``legacy``;
    3. only a run created by this invocation, on/after the effective date,
       may select the new policy;
    4. everything else stays legacy.
    """
    contract = pinned_contract(run)
    if contract is not None:
        pinned_version = str(contract.get("policy_version") or "")
        if pinned_version == LEGACY_POLICY_VERSION:
            return LEGACY_POLICY
        if pinned_version != BINARY_POLICY_VERSION:
            raise SameProductPolicyError(
                f"daily run pins an unsupported matching policy {pinned_version!r}"
            )
        pinned_model = str(contract.get("model_name") or "")
        bound = (policy.with_model(pinned_model) if pinned_model else policy).with_selected(True)
        if bound.contract_hash != str(contract.get("contract_hash") or ""):
            raise SameProductContractDriftError(
                "pinned matching contract of this business day differs from the deployed "
                "policy; refusing to switch mid-batch"
            )
        return bound.with_pinned_contract(contract)
    if run is not None:
        return LEGACY_POLICY
    if not created_in_this_invocation:
        return LEGACY_POLICY
    return policy if policy.selected else LEGACY_POLICY


def pin_same_product_contract(
    store: Any,
    token: Any,
    policy: SameProductPolicy,
    *,
    created_in_this_invocation: bool,
) -> dict[str, Any]:
    """Durably pin this batch's matching contract before any run/stage work.

    Uses the existing lease-guarded ``update_daily_metrics`` write path; no new
    SQL and no second writer.  Order matters (audit fix 1):

    1. an already pinned contract is authoritative: a matching contract is
       simply reused, whatever invocation is running now, so a same-day resume
       or a restarted process continues the batch;
    2. a *different* pinned contract is drift and blocks;
    3. only the first write of a new policy contract needs the invocation that
       created the business day's run; a legacy pin does not.
    """
    contract = policy.as_contract()
    run = store.get_run(token.business_date)
    existing = pinned_contract(run)
    if existing is not None:
        if existing.get("contract_hash") != contract["contract_hash"]:
            raise SameProductContractDriftError(
                "business day already pinned a different matching contract"
            )
        return existing
    if policy.is_binary:
        if not policy.model_name:
            raise SameProductPolicyError(
                "the attributes binary policy cannot be pinned without a model identifier"
            )
        if not created_in_this_invocation:
            raise SameProductContractDriftError(
                "the attributes binary policy may only be pinned by the invocation that "
                "created this business day's run"
            )
    store.update_daily_metrics(token, {CONTRACT_METRIC_KEY: contract})
    return contract


# ---------------------------------------------------------------------------
# Prompt and input fingerprint
# ---------------------------------------------------------------------------
def build_binary_prompt_text(
    query_str: str,
    sku_name: str,
    customer_attributes: Sequence[Mapping[str, Any]],
) -> str:
    """Instruction + the compact JSON, packaging evidence presented early."""
    groups = group_customer_attributes([dict(item) for item in customer_attributes])
    ordered_attributes = {
        # Packaging quantity / sales unit come before the long spec list so the
        # model checks the pricing basis first (audit fix 1).
        "技术身份": groups["技术身份"],
        "包装与销售配置": groups["包装与销售配置"],
        "技术规格": groups["技术规格"],
    }
    body = json.dumps(
        {
            "中核商品": {"标题": query_str, "属性": ordered_attributes},
            "商城商品": {"标题": sku_name},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return _BINARY_INSTRUCTION + "\n" + body


def model_input_fingerprint(
    policy: SameProductPolicy,
    model_name: str,
    query_str: str,
    sku_name: str,
    customer_attributes: Sequence[Mapping[str, Any]],
) -> str:
    """Local fingerprint of the *actual* model input, written onto the result.

    Never trusted from the model: the orchestrator computes it from the input
    it just sent, and the finalizer recomputes it from the frozen row.
    """
    bound = policy.with_model(model_name) if model_name else policy
    return "sha256:" + _sha256(
        _canonical_json(
            {
                "contract_hash": bound.contract_hash,
                "model": bound.model_name,
                "prompt_hash": BINARY_PROMPT_HASH,
                "query_str": query_str,
                "sku_name": sku_name,
                "attributes": customer_attribute_cache_key([dict(item) for item in customer_attributes]),
            }
        )
    )
