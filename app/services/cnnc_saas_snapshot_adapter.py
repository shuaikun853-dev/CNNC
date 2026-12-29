"""Read-only authoritative SaaS and CNNC snapshot discovery for incremental audit ticks."""

# customer 侧认证由 CnncAuthProvider 动态注入（access-token 头 + cookie token=AT-...）；
# customer cURL 模板仅提供 URL/body/K5 头模板，不作为凭证来源。

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Sequence
from urllib import error, request
from urllib.parse import urlparse

from scripts.auth_manager import AuthManager
from scripts.curl_utils import apply_curl_headers, internal_direct_opener, load_curl_command


TENANT_ID = "188605"
COMMODITY_POOL_ID = "222"
SAAS_QUERY_ALL_PATH = "/improxy/saas/iio2/sameAudit/queryAll"
SAAS_HOST = "saasportal.iio.com"
CNNC_TRUSTED_HOSTS = frozenset({"www.cnncmall.com", "one.cnncecp.com"})
CNNC_QUERY_PATH = "/emp/onecode/improxy/iio2/quasiStandardCommodityDocumentModel/query"
MAX_SAAS_PAGE_SIZE = 100_000
MAX_CUSTOMER_PAGE_SIZE = 100_000

# A server that ignores ``page`` replays the previous page.  The row count can
# still add up to ``count``, so pagination arithmetic cannot see it.
#
# Below this page size two byte-identical consecutive pages can be produced by
# legitimately duplicated rows (``snapshot_members.duplicate_ordinal`` models
# those), so whole-page equality is not evidence of a replay.  Production
# requests 100,000 rows per page and the default is 200, both far above it.
REPLAY_CHECK_MIN_PAGE_SIZE = 50
# Moving-window pagination re-delivers rows at a page boundary.  A single
# boundary row cannot be distinguished from a legitimate duplicate occurrence
# split by the boundary, so only a *contiguous, order-aligned* overlap of at
# least this many rows is treated as drift.  The identity comparison tolerates
# a mutated row inside the overlap; content equality is not required.
BOUNDARY_OVERLAP_MIN_ROWS = 2
BOUNDARY_OVERLAP_MAX_PROBE = 8

_DIAGNOSTIC_SECRET_PATTERN = re.compile(
    r"(?i)\b(token|access_token|refresh_token|authorization|cookie|password|secret|api_key|apikey|key)=[^&\s;,)]+"
)
_DIAGNOSTIC_URL_PATTERN = re.compile(r"(?i)https?://[^\s,;)\]]+")


def _redact_diagnostic_text(text: str, limit: int = 240) -> str:
    """Bounded, credential-free diagnostic text for persisted error strings.

    Snapshot reasons are internal fixed vocabulary plus side/page numbers and a
    customer ``documentId``; this is a defensive filter so a malformed upstream
    value can never leak a URL token/cookie into ``daily_status``/scheduler logs.
    """
    redacted = _DIAGNOSTIC_SECRET_PATTERN.sub(r"\1=<redacted>", str(text))
    redacted = _DIAGNOSTIC_URL_PATTERN.sub("<url>", redacted)
    redacted = " ".join(redacted.split())
    return redacted[:limit]


@dataclass(frozen=True)
class SnapshotFetchPolicy:
    page_size: int = 200
    request_timeout_seconds: float = 60.0
    max_attempts_per_page: int = 3
    max_elapsed_seconds: float = 180.0
    retry_sleep_seconds: float = 1.0
    saas_page_size: int | None = None
    customer_page_size: int | None = None
    # Two-sided observation coherence bound: the wall-clock gap between the
    # completion of the SaaS read and the completion of the customer read.
    # ``None`` observes the offset without enforcing it.  Exceeding the bound
    # does NOT void the fetch (that would risk an availability cliff); it marks
    # the observation unprovable, which the freeze gate rejects.
    max_cross_side_offset_seconds: float | None = 120.0

    def __post_init__(self) -> None:
        if not isinstance(self.page_size, int) or not 1 <= self.page_size <= 200:
            raise ValueError("page_size must be an integer between 1 and 200")
        for field_name, maximum in (
            ("saas_page_size", MAX_SAAS_PAGE_SIZE),
            ("customer_page_size", MAX_CUSTOMER_PAGE_SIZE),
        ):
            size = getattr(self, field_name)
            if size is not None and (type(size) is not int or not 1 <= size <= maximum):
                raise ValueError(f"{field_name} must be an integer between 1 and {maximum}")
        if self.max_cross_side_offset_seconds is not None:
            if not math.isfinite(float(self.max_cross_side_offset_seconds)) or float(
                self.max_cross_side_offset_seconds
            ) <= 0:
                raise ValueError(
                    "max_cross_side_offset_seconds must be positive and finite"
                )
        if not isinstance(self.max_attempts_per_page, int) or self.max_attempts_per_page <= 0:
            raise ValueError("max_attempts_per_page must be a positive integer")
        for field_name in (
            "request_timeout_seconds",
            "max_elapsed_seconds",
            "retry_sleep_seconds",
        ):
            value = float(getattr(self, field_name))
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{field_name} must be positive and finite")


@dataclass(frozen=True)
class SnapshotPageEvidence:
    side: str
    page: int
    row_count: int
    count: int
    payload_digest: str | None = None
    boundary_duplicate_singleton: int = 0


@dataclass(frozen=True)
class AuthoritativeSnapshot:
    observed_at_utc: datetime
    saas_rows: tuple[dict[str, Any], ...]
    customer_rows: tuple[dict[str, Any], ...]
    saas_count: int
    customer_count: int
    page_evidence: tuple[SnapshotPageEvidence, ...]
    source_label: str | None = None
    # Additive two-sided observation evidence (all optional so historical
    # snapshots/tests/fakes keep working unchanged).
    saas_started_at_utc: datetime | None = None
    saas_observed_at_utc: datetime | None = None
    customer_started_at_utc: datetime | None = None
    customer_observed_at_utc: datetime | None = None
    saas_content_digest: str | None = None
    customer_content_digest: str | None = None
    cross_side_offset_seconds: float | None = None
    # False when the declared cross-side bound was exceeded: the rows were
    # obtained, but the two sides cannot be proven to describe one coherent
    # moment.  Downstream may still use it for progress, never to freeze.
    observation_provable: bool = True


class SnapshotFetchExhausted(RuntimeError):
    def __init__(
        self,
        side: str,
        page: int,
        attempts: int,
        elapsed_seconds: float,
        last_cause: BaseException | None,
    ) -> None:
        self.side = side
        self.page = page
        self.attempts = attempts
        self.elapsed_seconds = elapsed_seconds
        self.last_cause = last_cause
        cause_name = type(last_cause).__name__ if last_cause is not None else "deadline"
        super().__init__(
            f"{side} page {page} discovery exhausted after {attempts} attempts "
            f"in {elapsed_seconds:.3f}s: {cause_name}"
        )

    def diagnostic(self) -> str:
        """Bounded, credential-free persisted diagnostic (class + context)."""
        cause_name = (
            type(self.last_cause).__name__ if self.last_cause is not None else "deadline"
        )
        return (
            f"SnapshotFetchExhausted(side={self.side},page={self.page},"
            f"attempts={self.attempts},elapsed_seconds={self.elapsed_seconds:.1f},"
            f"last_cause={cause_name})"
        )


class SnapshotConsistencyDrift(RuntimeError):
    """Pagination observed the authoritative source moving mid-fetch.

    A drifting round (count change, empty page, overrun, underrun, repeated
    page payload, boundary overlap) proves the rows collected so far belong to
    no single source state, so the entire round is voided and pagination
    restarts from page 1 under the original absolute deadline.

    ``causes`` preserves every round's concrete cause, not only the last one,
    so a retried drift stays diagnosable after the retries are over.
    """

    def __init__(
        self,
        side: str,
        reason: str,
        *,
        causes: Sequence[str] = (),
        round_number: int | None = None,
    ) -> None:
        self.side = side
        self.reason = reason
        self.causes = tuple(str(cause) for cause in causes)
        self.round_number = round_number
        super().__init__(f"{side} snapshot consistency drift: {reason}")

    def diagnostic(self) -> str:
        """Bounded, credential-free persisted diagnostic (class + side + causes)."""
        parts = [
            f"side={_redact_diagnostic_text(self.side, 40)}",
            f"reason={_redact_diagnostic_text(self.reason)}",
        ]
        if self.causes:
            parts.append(f"rounds={len(self.causes)}")
            parts.append(
                "causes=["
                + "; ".join(_redact_diagnostic_text(cause, 90) for cause in self.causes)
                + "]"
            )
        return f"SnapshotConsistencyDrift({','.join(parts)})"


SNAPSHOT_DRIFT_MAX_ROUNDS = 3


def _canonical_row_text(row: Mapping[str, Any]) -> str:
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _page_payload_digest(rows: Sequence[Mapping[str, Any]]) -> str:
    """Order-sensitive digest of one page payload.

    Exact duplicate rows are legitimate (``snapshot_members`` models them via
    ``duplicate_ordinal``), so only a repeated *whole page* is treated as a
    replay.  The digest set catches both adjacent and non-adjacent replays.
    """
    digest = hashlib.sha256()
    for row in rows:
        digest.update(_canonical_row_text(row).encode("utf-8"))
        digest.update(b"\x1e")
    return digest.hexdigest()


def _page_digest_chain(page_digests: Sequence[str | None]) -> str | None:
    """Stable content digest for one side derived from its ordered page digests."""
    if not page_digests or any(digest is None for digest in page_digests):
        return None
    chain = hashlib.sha256()
    for digest in page_digests:
        chain.update(str(digest).encode("ascii"))
        chain.update(b"\x1e")
    return chain.hexdigest()


def _occurrence_identity(row: Mapping[str, Any]) -> tuple[str, str, str]:
    """The downstream occurrence identity, without any uniqueness requirement.

    Matches ``daily_audit_store.ingest_snapshot``'s occurrence key
    ``(vCommodityId|documentId, skuId, extLink.strip())``; legitimate repeats
    of this key are exactly what ``duplicate_ordinal`` models.
    """
    document = str(row.get("vCommodityId") or row.get("documentId") or "").strip()
    sku = str(row.get("skuId") or "").strip()
    url = str(row.get("extLink") or "").strip()
    return document, sku, url


class _RetryableSnapshotResponse(RuntimeError):
    pass


class CnncSaasSnapshotAdapter:
    def __init__(
        self,
        saas_curl: Mapping[str, Any] | str | Path,
        customer_curl: Mapping[str, Any] | str | Path,
        *,
        policy: SnapshotFetchPolicy | None = None,
        auth_manager: AuthManager | None = None,
        cnnc_provider: Any | None = None,
        cnnc_allow_refresh: bool = True,
        opener: Any | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._saas_config = self._load_config(saas_curl)
        self._customer_config = self._load_config(customer_curl)
        self.policy = policy or SnapshotFetchPolicy()
        self.auth_manager = auth_manager
        self.cnnc_provider = cnnc_provider
        self.cnnc_allow_refresh = cnnc_allow_refresh
        self._opener = opener or internal_direct_opener()
        self._monotonic = monotonic
        self._sleep = sleep
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _load_config(config: Mapping[str, Any] | str | Path) -> dict[str, Any]:
        if isinstance(config, (str, Path)):
            return dict(load_curl_command(Path(config)))
        return dict(config)

    @staticmethod
    def _request_body(config: Mapping[str, Any], side: str) -> dict[str, Any]:
        raw_body = config.get("data", config.get("body", ""))
        try:
            body = json.loads(str(raw_body or "{}"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{side} cURL request body is not valid JSON") from exc
        if not isinstance(body, dict):
            raise ValueError(f"{side} cURL request body must be a JSON object")
        return body

    @staticmethod
    def _validate_endpoint(
        config: Mapping[str, Any],
        side: str,
        expected_host: str | Collection[str],
        expected_path: str,
    ) -> None:
        parsed = urlparse(str(config.get("url") or ""))
        if parsed.scheme.lower() not in {"http", "https"}:
            raise ValueError(f"{side} cURL scheme must be http or https")
        if isinstance(expected_host, str):
            trusted_hosts = {expected_host.lower()}
        else:
            trusted_hosts = {host.lower() for host in expected_host}
        if (parsed.hostname or "").lower() not in trusted_hosts:
            raise ValueError(f"{side} cURL host is not trusted")
        if parsed.path != expected_path:
            raise ValueError(f"{side} cURL path is not the authoritative query endpoint")
        if str(config.get("method") or "POST").upper() != "POST":
            raise ValueError(f"{side} cURL method must be POST")

    def _validate_scope(self) -> tuple[dict[str, Any], dict[str, Any]]:
        saas_body = self._request_body(self._saas_config, "saas")
        customer_body = self._request_body(self._customer_config, "customer")
        self._validate_endpoint(self._saas_config, "saas", SAAS_HOST, SAAS_QUERY_ALL_PATH)
        self._validate_endpoint(self._customer_config, "customer", CNNC_TRUSTED_HOSTS, CNNC_QUERY_PATH)
        if str(saas_body.get("tenantId")) != TENANT_ID:
            raise ValueError("saas tenant scope must be 188605")
        if str(saas_body.get("commodityPoolId")) != COMMODITY_POOL_ID:
            raise ValueError("saas commodity pool scope must be 222")
        if customer_body.get("sassCheckStatuss") != ["0"]:
            raise ValueError("customer cURL must retain sassCheckStatuss == ['0']")
        return saas_body, customer_body

    @staticmethod
    def _rows_from_response(payload: Mapping[str, Any], side: str) -> list[dict[str, Any]]:
        rows: Any = payload.get("rows")
        if rows is None:
            nested = payload.get("data")
            if isinstance(nested, Mapping):
                rows = nested.get("rows", nested.get("records"))
            else:
                rows = nested
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise RuntimeError(f"{side} response rows must be a list of objects")
        return rows

    @staticmethod
    def _count_from_response(payload: Mapping[str, Any], side: str) -> int:
        value: Any = payload.get("count")
        if value is None and isinstance(payload.get("data"), Mapping):
            nested = payload["data"]
            value = nested.get("count", nested.get("total"))
        if isinstance(value, bool):
            raise RuntimeError(f"{side} response count is invalid")
        try:
            count = int(value)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"{side} response count is invalid") from exc
        if count < 0:
            raise RuntimeError(f"{side} response count is invalid")
        return count

    @staticmethod
    def _is_retryable_response(payload: Mapping[str, Any]) -> bool:
        code = str(payload.get("rspCode") or "")
        return bool(payload.get("retryable")) or code in {
            "408",
            "429",
            "500",
            "502",
            "503",
            "504",
            "TEMPORARY_ERROR",
            "RETRYABLE",
        }

    @staticmethod
    def _decode_response(response: Any) -> dict[str, Any]:
        headers = getattr(response, "headers", None)
        charset = headers.get_content_charset() if headers is not None else None
        payload = json.loads(response.read().decode(charset or "utf-8"))
        if not isinstance(payload, dict):
            raise RuntimeError("response must be a JSON object")
        return payload

    def _request_factory(
        self,
        config: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Callable[[], request.Request]:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        method = str(config.get("method") or "POST").upper()

        def factory() -> request.Request:
            outbound = request.Request(str(config.get("url") or ""), data=body, method=method)
            apply_curl_headers(
                outbound,
                config.get("headers") or [],
                str(config.get("cookie") or ""),
            )
            return outbound

        return factory

    @staticmethod
    def _is_retryable_exception(exc: BaseException) -> bool:
        if isinstance(exc, error.HTTPError):
            return exc.code in {408, 429} or 500 <= exc.code <= 599
        return isinstance(exc, (error.URLError, TimeoutError, OSError, json.JSONDecodeError, _RetryableSnapshotResponse))

    def _request_page(
        self,
        side: str,
        page: int,
        config: Mapping[str, Any],
        payload: Mapping[str, Any],
        deadline: float,
        started_at: float,
    ) -> dict[str, Any]:
        attempts = 0
        last_cause: BaseException | None = None
        factory = self._request_factory(config, payload)
        while attempts < self.policy.max_attempts_per_page:
            now = self._monotonic()
            remaining_seconds = deadline - now
            if remaining_seconds <= 0:
                raise SnapshotFetchExhausted(
                    side, page, attempts, max(now - started_at, 0.0), last_cause
                )
            attempts += 1
            timeout = min(self.policy.request_timeout_seconds, remaining_seconds)
            try:
                if side == "saas" and self.auth_manager is not None:
                    response_payload = self.auth_manager.request_json(
                        "saas",
                        factory,
                        read_only=True,
                        opener=self._opener,
                        timeout=timeout,
                    )
                elif side == "customer" and self.cnnc_provider is not None:
                    # CnncAuthProvider 自带一次「刷新 + 重试」；其 CnncAuthError
                    # 不属于可重试异常，会直接向上传播（认证失败即 fail-fast）。
                    # deadline 为绝对单调时刻，透传后认证刷新也受同一截止约束。
                    request_kwargs = {
                        "read_only": True,
                        "opener": self._opener,
                        "timeout": timeout,
                        "deadline_monotonic": deadline,
                    }
                    if not self.cnnc_allow_refresh:
                        request_kwargs["allow_refresh"] = False
                    response_payload = self.cnnc_provider.request_json_cnnc(
                        factory, **request_kwargs
                    )
                else:
                    with self._opener.open(factory(), timeout=timeout) as response:
                        response_payload = self._decode_response(response)
                now = self._monotonic()
                if now > deadline:
                    raise SnapshotFetchExhausted(
                        side, page, attempts, max(now - started_at, 0.0), TimeoutError("discovery deadline exceeded")
                    )
                if not isinstance(response_payload, dict):
                    raise RuntimeError(f"{side} response must be a JSON object")
                if str(response_payload.get("rspCode")) != "0000":
                    if self._is_retryable_response(response_payload):
                        raise _RetryableSnapshotResponse(f"{side} retryable response")
                    raise RuntimeError(f"{side} response rspCode is not 0000")
                return response_payload
            except Exception as exc:
                if not self._is_retryable_exception(exc):
                    raise
                last_cause = exc

            now = self._monotonic()
            remaining_seconds = deadline - now
            if attempts >= self.policy.max_attempts_per_page or remaining_seconds <= 0:
                raise SnapshotFetchExhausted(
                    side, page, attempts, max(now - started_at, 0.0), last_cause
                ) from None
            self._sleep(min(self.policy.retry_sleep_seconds, remaining_seconds))

        raise SnapshotFetchExhausted(
            side,
            page,
            attempts,
            max(self._monotonic() - started_at, 0.0),
            last_cause,
        )

    @staticmethod
    def _echoed_page(payload: Mapping[str, Any]) -> int | None:
        """Return the page number the server claims to have answered, if any.

        The upstream contract is undocumented; this opportunistic guard only
        fires when the response actually carries an integer page field, so it
        can catch a server that answers a different page than the one
        requested without inventing a sort order.  Absent -> no opinion.
        """

        def _value(mapping: Mapping[str, Any]) -> int | None:
            for key in ("page", "pageNum", "pageIndex"):
                value = mapping.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    return value
            return None

        direct = _value(payload)
        if direct is not None:
            return direct
        nested = payload.get("data")
        if isinstance(nested, Mapping):
            return _value(nested)
        return None

    @staticmethod
    def _boundary_overlap(
        rows: Sequence[Mapping[str, Any]],
        page_rows: Sequence[Mapping[str, Any]],
    ) -> tuple[int, int]:
        """Return ``(overlap_rows, content_mismatches)`` for a page-boundary overlap.

        Conservative by construction and never a unique-key dedupe: the
        downstream occurrence identity legitimately repeats
        (``duplicate_ordinal``), so only a *contiguous, order-aligned* overlap
        of ``BOUNDARY_OVERLAP_MIN_ROWS`` or more rows is drift.  The identity
        comparison tolerates mutated row content, so a shifted window whose
        boundary row changed between the two page reads is still detected.  A
        single overlapping boundary row is indistinguishable from a legitimate
        duplicate split and is recorded as evidence, not voided.
        """
        probe = min(BOUNDARY_OVERLAP_MAX_PROBE, len(rows), len(page_rows))
        if probe < BOUNDARY_OVERLAP_MIN_ROWS:
            return 0, 0
        tail = list(rows[-probe:])
        head = list(page_rows[:probe])
        for size in range(probe, BOUNDARY_OVERLAP_MIN_ROWS - 1, -1):
            if [_occurrence_identity(row) for row in tail[-size:]] == [
                _occurrence_identity(row) for row in head[:size]
            ]:
                mismatches = sum(
                    1
                    for left, right in zip(tail[-size:], head[:size])
                    if _canonical_row_text(left) != _canonical_row_text(right)
                )
                return size, mismatches
        return 0, 0

    @staticmethod
    def _boundary_duplicate_singleton(
        rows: Sequence[Mapping[str, Any]],
        page_rows: Sequence[Mapping[str, Any]],
    ) -> int:
        if not rows or not page_rows:
            return 0
        return int(_occurrence_identity(rows[-1]) == _occurrence_identity(page_rows[0]))

    def _fetch_side(
        self,
        side: str,
        config: Mapping[str, Any],
        base_body: Mapping[str, Any],
        deadline: float,
        started_at: float,
    ) -> tuple[tuple[dict[str, Any], ...], int, tuple[SnapshotPageEvidence, ...]]:
        causes: list[str] = []
        for attempt in range(1, SNAPSHOT_DRIFT_MAX_ROUNDS + 1):
            try:
                return self._fetch_side_round(side, config, base_body, deadline, started_at)
            except SnapshotConsistencyDrift as drift:
                # A drifted round is void: nothing it collected may leak into
                # an authoritative snapshot.  Restart from page 1 while every
                # round still shares the same absolute deadline.  Keep every
                # concrete round cause (including page-level detail) so retries
                # cannot erase the trigger.
                cause_text = drift.reason
                if drift.causes:
                    cause_text = f"{cause_text} ({'; '.join(drift.causes)})"
                causes.append(f"round {attempt}: {cause_text}")
                if attempt >= SNAPSHOT_DRIFT_MAX_ROUNDS or self._monotonic() >= deadline:
                    raise SnapshotConsistencyDrift(
                        drift.side,
                        drift.reason,
                        causes=tuple(causes),
                        round_number=attempt,
                    ) from None
        raise AssertionError("unreachable drift retry loop")

    def _fetch_side_round(
        self,
        side: str,
        config: Mapping[str, Any],
        base_body: Mapping[str, Any],
        deadline: float,
        started_at: float,
    ) -> tuple[tuple[dict[str, Any], ...], int, tuple[SnapshotPageEvidence, ...]]:
        rows: list[dict[str, Any]] = []
        evidence: list[SnapshotPageEvidence] = []
        expected_count: int | None = None
        page_size = self.policy.saas_page_size if side == "saas" else self.policy.customer_page_size
        limit = page_size or self.policy.page_size
        seen_page_digests: dict[str, int] = {}
        page = 1
        while expected_count is None or len(rows) < expected_count:
            payload = {**base_body, "page": page, "limit": limit}
            response_payload = self._request_page(
                side, page, config, payload, deadline, started_at
            )
            page_rows = self._rows_from_response(response_payload, side)
            count = self._count_from_response(response_payload, side)
            if expected_count is None:
                expected_count = count
            elif count != expected_count:
                raise SnapshotConsistencyDrift(side, "count changed during pagination")
            echoed_page = self._echoed_page(response_payload)
            if echoed_page is not None and echoed_page != page:
                raise SnapshotConsistencyDrift(
                    side,
                    "response page echo mismatch",
                    causes=(f"requested {page}, server answered {echoed_page}",),
                )
            if not page_rows and len(rows) < count:
                raise SnapshotConsistencyDrift(side, "empty page before count")
            if len(rows) + len(page_rows) > count:
                raise SnapshotConsistencyDrift(side, "pagination overrun")
            page_digest = _page_payload_digest(page_rows)
            # Below REPLAY_CHECK_MIN_PAGE_SIZE, identical pages are producible
            # by legitimately duplicated rows; both replay and boundary guards
            # stay off there.  Production (100_000) and the default (200) are
            # far above the gate.
            replay_checks_apply = limit >= REPLAY_CHECK_MIN_PAGE_SIZE
            if replay_checks_apply:
                repeated_page = seen_page_digests.get(page_digest)
                if repeated_page is not None:
                    raise SnapshotConsistencyDrift(
                        side,
                        "repeated page payload",
                        causes=(f"page {page} repeats page {repeated_page}",),
                    )
                seen_page_digests[page_digest] = page
                overlap_rows, content_mismatches = self._boundary_overlap(rows, page_rows)
                if overlap_rows:
                    detail = (
                        f"{overlap_rows} rows overlapped at page {page - 1}/{page}"
                    )
                    if content_mismatches:
                        detail += f" ({content_mismatches} content-changed)"
                    raise SnapshotConsistencyDrift(
                        side, "page boundary overlap", causes=(detail,)
                    )
                boundary_singleton = self._boundary_duplicate_singleton(rows, page_rows)
            else:
                boundary_singleton = 0
            rows.extend(page_rows)
            evidence.append(
                SnapshotPageEvidence(
                    side,
                    page,
                    len(page_rows),
                    count,
                    page_digest,
                    boundary_singleton,
                )
            )
            if len(rows) == count:
                break
            page += 1
        if expected_count is None or len(rows) != expected_count:
            raise SnapshotConsistencyDrift(side, "pagination underrun")
        return tuple(rows), expected_count, tuple(evidence)

    def _observed_at(self) -> datetime:
        moment = self._wall_clock()
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("wall_clock must return an explicit-timezone datetime")
        return moment.astimezone(timezone.utc)

    def fetch(
        self,
        *,
        source_label: str | None = None,
        max_elapsed_seconds: float | None = None,
    ) -> AuthoritativeSnapshot:
        if max_elapsed_seconds is not None:
            try:
                max_elapsed_seconds = float(max_elapsed_seconds)
            except (TypeError, ValueError) as exc:
                raise ValueError("max_elapsed_seconds must be positive and finite") from exc
            if not math.isfinite(max_elapsed_seconds) or max_elapsed_seconds <= 0:
                raise ValueError("max_elapsed_seconds must be positive and finite")
        saas_body, customer_body = self._validate_scope()
        started_at = self._monotonic()
        deadline = started_at + min(self.policy.max_elapsed_seconds, max_elapsed_seconds or self.policy.max_elapsed_seconds)
        saas_started_at = self._observed_at()
        saas_rows, saas_count, saas_pages = self._fetch_side(
            "saas", self._saas_config, saas_body, deadline, started_at
        )
        saas_observed_at = self._observed_at()
        customer_started_at = self._observed_at()
        customer_rows, customer_count, customer_pages = self._fetch_side(
            "customer", self._customer_config, customer_body, deadline, started_at
        )
        customer_observed_at = self._observed_at()
        observed_at_utc = self._observed_at()
        cross_side_offset_seconds = max(
            0.0, (customer_observed_at - saas_observed_at).total_seconds()
        )
        bound = self.policy.max_cross_side_offset_seconds
        observation_provable = bound is None or (
            cross_side_offset_seconds <= float(bound) + 1e-9
        )
        return AuthoritativeSnapshot(
            observed_at_utc=observed_at_utc,
            saas_rows=saas_rows,
            customer_rows=customer_rows,
            saas_count=saas_count,
            customer_count=customer_count,
            page_evidence=(*saas_pages, *customer_pages),
            source_label=source_label,
            saas_started_at_utc=saas_started_at,
            saas_observed_at_utc=saas_observed_at,
            customer_started_at_utc=customer_started_at,
            customer_observed_at_utc=customer_observed_at,
            saas_content_digest=_page_digest_chain(
                [page.payload_digest for page in saas_pages]
            ),
            customer_content_digest=_page_digest_chain(
                [page.payload_digest for page in customer_pages]
            ),
            cross_side_offset_seconds=cross_side_offset_seconds,
            observation_provable=observation_provable,
        )

    def fetch_customer_documents(
        self,
        *,
        max_elapsed_seconds: float | None = None,
    ) -> AuthoritativeSnapshot:
        """Customer-side-only read for the prewarm scanner recovery (Issue #9).

        Same frozen scope validation and the same customer pagination/retry/drift
        machinery as fetch(); only the SaaS side is skipped so the per-minute
        sidecar never repeats the heavy SaaS query work.
        """
        if max_elapsed_seconds is not None:
            try:
                max_elapsed_seconds = float(max_elapsed_seconds)
            except (TypeError, ValueError) as exc:
                raise ValueError("max_elapsed_seconds must be positive and finite") from exc
            if not math.isfinite(max_elapsed_seconds) or max_elapsed_seconds <= 0:
                raise ValueError("max_elapsed_seconds must be positive and finite")
        _saas_body, customer_body = self._validate_scope()
        started_at = self._monotonic()
        deadline = started_at + min(
            self.policy.max_elapsed_seconds,
            max_elapsed_seconds or self.policy.max_elapsed_seconds,
        )
        customer_started_at = self._observed_at()
        customer_rows, customer_count, customer_pages = self._fetch_side(
            "customer", self._customer_config, customer_body, deadline, started_at
        )
        customer_observed_at = self._observed_at()
        return AuthoritativeSnapshot(
            observed_at_utc=self._observed_at(),
            saas_rows=(),
            customer_rows=customer_rows,
            saas_count=0,
            customer_count=customer_count,
            page_evidence=customer_pages,
            customer_started_at_utc=customer_started_at,
            customer_observed_at_utc=customer_observed_at,
            customer_content_digest=_page_digest_chain(
                [page.payload_digest for page in customer_pages]
            ),
            cross_side_offset_seconds=None,
            observation_provable=True,
        )


def snapshot_to_json_payloads(snapshot: AuthoritativeSnapshot) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return legacy-compatible JSON payloads without changing row order or multiplicity."""

    return (
        {
            "rspCode": "0000",
            "count": snapshot.saas_count,
            "rows": list(snapshot.saas_rows),
            "success": True,
        },
        {
            "rspCode": "0000",
            "count": snapshot.customer_count,
            "rows": list(snapshot.customer_rows),
            "success": True,
        },
    )
