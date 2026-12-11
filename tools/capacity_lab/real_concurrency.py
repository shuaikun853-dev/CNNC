"""Real model-concurrency measurement for Issue #55 (not a projection).

Why this module exists
----------------------
The offline capacity lab (``tools/capacity_lab``) charges ``latency / concurrency``
of virtual time per call while running a *single* engine worker.  That is an
aggregate throughput *projection*: because C is a latency divisor, any C can be
"demonstrated", so the lab can never falsify a concurrency choice.  Issue #55
requires real measurements with real workers and real in-flight requests.

This module runs the **real production path** -- ``ModelExecutionGate`` plus
``app.services.title_match_model_adapter`` -- against a loopback fake provider,
so every "concurrent" request is a real OS thread with a real socket.  It reports
the concurrency the *provider* actually observed, the achieved QPS, and the
latency distribution.

Safety
------
* The provider is always a local ``http.server`` double; a non-loopback base URL
  is refused, so this can never generate load against a real provider.
* No credentials are read; a synthetic key is set only inside this process.
* All artefacts go under the caller-supplied output directory.

Live providers stay ``LIVE_PROVIDER_NOT_VERIFIED``: an authorized isolated
provider quota is still required to claim production QPS.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:  # pragma: no cover - import bootstrap
    sys.path.insert(0, str(PROJECT_ROOT))

#: Concurrency tiers Issue #55 requires evidence for.
DEFAULT_TIERS: tuple[int, ...] = (4, 12, 32, 64, 128, 256)

#: The binary response protocol labels (key = 是否同款, value = 是同款).
_LABEL_KEY = "\u662f\u5426\u540c\u6b3e"
_REASON_KEY = "\u539f\u56e0"
_SAME_VALUE = "\u662f\u540c\u6b3e"

_LIVE_PROVIDER_MARKER = "LIVE_PROVIDER_NOT_VERIFIED"

#: Listen backlog for the loopback double.  It must be large enough that the
#: *provider* never refuses a connection: a refused connection would masquerade
#: as a client-side concurrency limit.
_PROVIDER_BACKLOG = 4096


class _ProviderServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with an explicit listen backlog (class-level)."""

    request_queue_size = _PROVIDER_BACKLOG
    daemon_threads = True
    allow_reuse_address = True


class RealConcurrencyError(RuntimeError):
    """The measurement harness itself is misconfigured."""


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return float(ordered[index])


class _FakeProvider:
    """Loopback HTTP double that records the true concurrent in-flight count."""

    def __init__(self, latency_seconds: float) -> None:
        if latency_seconds <= 0:
            raise RealConcurrencyError("latency_seconds must be positive")
        self.latency_seconds = float(latency_seconds)
        self._lock = threading.Lock()
        self.inflight = 0
        self.max_inflight = 0
        self.calls = 0
        self.failures = 0

        class Handler(BaseHTTPRequestHandler):
            # ``HTTP/1.0`` + an explicit Content-Length keeps every exchange a
            # single self-delimiting response: no keep-alive stalls can be
            # mistaken for concurrency limits.
            protocol_version = "HTTP/1.0"

            def do_POST(self) -> None:  # noqa: N802 - stdlib naming
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                with provider._lock:
                    provider.inflight += 1
                    provider.calls += 1
                    provider.max_inflight = max(provider.max_inflight, provider.inflight)
                try:
                    time.sleep(provider.latency_seconds)
                    inner = json.dumps(
                        {_LABEL_KEY: _SAME_VALUE, _REASON_KEY: "ok"}, ensure_ascii=False
                    )
                    body = json.dumps(
                        {"choices": [{"message": {"content": inner}}]},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception:  # pragma: no cover - defensive
                    with provider._lock:
                        provider.failures += 1
                    raise
                finally:
                    with provider._lock:
                        provider.inflight -= 1

            def log_message(self, *args: Any) -> None:  # silence the access log
                return

        provider = self
        # ``TCPServer.__init__`` calls ``server_activate()`` -> ``listen()``, so
        # the backlog must be a CLASS attribute.  Assigning ``request_queue_size``
        # after construction silently keeps the default of 5, and every connection
        # above 5 is refused (WinError 10061) - which looks exactly like a client
        # concurrency ceiling.  That mistake invalidated a whole measurement pass.
        self._server = _ProviderServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return "http://%s:%d/v1/chat/completions" % (host, port)

    def __enter__(self) -> "_FakeProvider":
        self._thread.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self._server.shutdown()
        self._server.server_close()

    def reset_counters(self) -> None:
        with self._lock:
            self.calls = 0
            self.max_inflight = 0
            self.failures = 0


def _require_loopback(base_url: str) -> None:
    allowed = ("127.0.0.1", "localhost", "::1", "[::1]")
    if not any(host in base_url for host in allowed):
        raise RealConcurrencyError(
            "refusing a non-loopback provider (%s); real-provider load needs an "
            "authorized isolated quota" % base_url
        )


@dataclass(frozen=True)
class TierResult:
    concurrency: int
    calls: int
    latency_seconds: float
    wall_seconds: float
    observed_max_inflight: int
    qps: float
    efficiency: float
    latencies: tuple[float, ...] = field(default_factory=tuple)
    errors: tuple[str, ...] = field(default_factory=tuple)

    @property
    def p50(self) -> float:
        return _percentile(self.latencies, 0.50)

    @property
    def p95(self) -> float:
        return _percentile(self.latencies, 0.95)

    @property
    def p99(self) -> float:
        return _percentile(self.latencies, 0.99)

    def as_dict(self) -> dict[str, Any]:
        return {
            "concurrency": self.concurrency,
            "calls": self.calls,
            "latency_seconds": round(self.latency_seconds, 4),
            "wall_seconds": round(self.wall_seconds, 4),
            "observed_max_inflight": self.observed_max_inflight,
            "qps": round(self.qps, 3),
            "concurrency_efficiency": round(self.efficiency, 4),
            "latency_p50": round(self.p50, 4),
            "latency_p95": round(self.p95, 4),
            "latency_p99": round(self.p99, 4),
            "error_count": len(self.errors),
            "errors": list(self.errors[:5]),
        }


def measure_tier(
    concurrency: int,
    *,
    calls: int | None = None,
    latency_seconds: float = 0.05,
    run_dir: Path,
) -> TierResult:
    """Run ``calls`` real model calls with ``concurrency`` real worker threads."""
    from app.services import model_execution_gate as gate_module
    from app.services.title_match_model_adapter import (
        TitleMatchModelRequest,
        call_title_match_model_batch,
    )

    if concurrency < 1:
        raise RealConcurrencyError("concurrency must be positive")
    total_calls = int(calls if calls is not None else max(4 * concurrency, 32))
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)

    samples: list[float] = []
    errors: list[str] = []
    samples_lock = threading.Lock()

    with _FakeProvider(latency_seconds) as provider:
        _require_loopback(provider.base_url)
        os.environ["TITLE_MATCH_MODEL_API_KEY"] = "synthetic-issue55-not-a-real-key"
        os.environ["TITLE_MATCH_MODEL_BASE_URL"] = provider.base_url
        os.environ["TITLE_MATCH_MODEL_NAME"] = "loopback-fake-model"
        os.environ["TITLE_MATCH_MODEL_TIMEOUT"] = "60"

        def one(index: int) -> None:
            req = TitleMatchModelRequest(
                query_str="query-%d" % index,
                sku_name="sku-%d" % index,
                policy_version="attributes_binary_v1",
            )
            started = time.perf_counter()
            try:
                with gate_module.model_scope(
                    source="real-concurrency-probe",
                    business_date="2026-12-10",
                    batch_key="tier%d-%d" % (concurrency, index),
                    row_count=1,
                    run_dir=run_dir,
                    model_name="loopback-fake-model",
                ):
                    call_title_match_model_batch([req], timeout_seconds=60.0)
            except BaseException as exc:  # recorded, never hidden
                with samples_lock:
                    errors.append("%s: %s" % (type(exc).__name__, exc))
            finally:
                with samples_lock:
                    samples.append(time.perf_counter() - started)

        gate_module.reset_gate_for_tests()
        gate_module.get_gate().configure(limit=concurrency)

        wall_start = time.monotonic()
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            list(pool.map(one, range(total_calls)))
        wall = time.monotonic() - wall_start

        observed = provider.max_inflight
        seen_calls = provider.calls
        failures = provider.failures

    ideal = total_calls * latency_seconds / concurrency
    return TierResult(
        concurrency=concurrency,
        calls=total_calls,
        latency_seconds=latency_seconds,
        wall_seconds=wall,
        observed_max_inflight=observed,
        qps=(seen_calls / wall) if wall > 0 else 0.0,
        efficiency=(ideal / wall) if wall > 0 else 0.0,
        latencies=tuple(samples),
        errors=tuple(errors) + (("provider_failures=%d" % failures,) if failures else ()),
    )


def run_sweep(
    tiers: Iterable[int] = DEFAULT_TIERS,
    *,
    latency_seconds: float = 0.05,
    calls_per_tier: int | None = None,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    """Measure every tier and optionally write JSON + Markdown evidence."""
    results = [
        measure_tier(
            int(tier),
            calls=calls_per_tier,
            latency_seconds=latency_seconds,
            run_dir=(Path(out_dir) / ("tier_%d" % int(tier))) if out_dir else Path(
                os.environ.get("TEMP", ".")) / "cnnc-real-concurrency" / ("tier_%d" % int(tier)),
        )
        for tier in tiers
    ]
    payload = {
        "kind": "real_model_concurrency_sweep",
        "measurement": "real_threads_real_sockets",
        "not_a_projection": True,
        "live_provider": _LIVE_PROVIDER_MARKER,
        "latency_seconds": latency_seconds,
        "tiers": [result.as_dict() for result in results],
    }
    if out_dir is not None:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "model_concurrency.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (out / "model_concurrency.md").write_text(_render_markdown(payload), encoding="utf-8")
    return payload


def _render_markdown(payload: Mapping[str, Any]) -> str:
    lines = [
        "# Real model concurrency sweep (Issue #55)",
        "",
        "Method: production `ModelExecutionGate` + `title_match_model_adapter`",
        "against a loopback fake provider. Every concurrent request is a real",
        "thread with a real socket. This is **not** an `L/C` projection.",
        "",
        "`observed_max_inflight` is the peak concurrent count the provider itself",
        "recorded; `efficiency` compares wall time with the ideal `N*L/C`.",
        "",
        "| tier | calls | observed max in-flight | wall s | QPS | efficiency | p50 s | p95 s | errors |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for tier in payload["tiers"]:
        lines.append(
            "| %d | %d | %d | %.3f | %.2f | %.1f%% | %.3f | %.3f | %d |"
            % (
                tier["concurrency"],
                tier["calls"],
                tier["observed_max_inflight"],
                tier["wall_seconds"],
                tier["qps"],
                100.0 * tier["concurrency_efficiency"],
                tier["latency_p50"],
                tier["latency_p95"],
                tier["error_count"],
            )
        )
    lines += [
        "",
        "> Provider row is a loopback double with a constant latency, so this",
        "> measures the *client* concurrency path (gate, worker threads, adapter,",
        "> HTTP), not real Provider capacity. Real Provider QPS remains",
        "> `LIVE_PROVIDER_NOT_VERIFIED` until an authorized isolated quota exists.",
        "",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=None, help="evidence output directory")
    parser.add_argument("--latency", type=float, default=0.05, help="fake provider latency (s)")
    parser.add_argument("--calls", type=int, default=None, help="calls per tier")
    parser.add_argument(
        "--tiers", default=",".join(str(tier) for tier in DEFAULT_TIERS),
        help="comma separated concurrency tiers",
    )
    args = parser.parse_args(argv)
    tiers = tuple(int(part) for part in args.tiers.split(",") if part.strip())
    payload = run_sweep(
        tiers, latency_seconds=args.latency, calls_per_tier=args.calls, out_dir=args.out
    )
    print(_render_markdown(payload))
    if args.out is not None:
        print("evidence written to %s" % args.out)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
