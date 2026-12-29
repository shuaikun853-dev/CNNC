"""Dedicated manual-login worker for the v1.3 coordinator.

The worker owns one fresh E-drive Chrome profile, never attaches to an old
window, never fills/submits forms itself, and keeps the captured token only in
memory until the conditioned publisher writes it.  Worker logs contain fixed
status codes only; no token/cookie/raw response is written to stdout/stderr or
coordinator metadata.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import os
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import psutil

from app.services.cnnc_login_coordinator import (
    CANCELLED,
    FAILED,
    STARTING,
    StaleLoginTask,
    VERIFYING,
    WAITING_USER,
    LoginCoordinator,
    LoginCoordinatorError,
    LoginTask,
)
from app.services.daily_audit_store import LeaseUnavailable, ProcessLock
from scripts import cnnc_auth_core as core
from scripts import cnnc_auth_refresh as refresh


def _emit(code: str) -> None:
    print(code, flush=True)


def _stop_owned_child(child: subprocess.Popen) -> None:
    """Stop only the driver process tree created by this worker invocation."""

    try:
        root = psutil.Process(child.pid)
        owned = root.children(recursive=True)
    except Exception:  # noqa: BLE001
        owned = []
    for process in owned + [None]:
        try:
            if process is None:
                child.terminate()
            else:
                process.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        child.wait(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            child.kill()
        except Exception:  # noqa: BLE001
            pass
        for process in owned:
            try:
                process.kill()
            except Exception:  # noqa: BLE001
                pass


def _reader(stream, output: "queue.Queue[str | None]") -> None:
    try:
        for raw in iter(stream.readline, ""):
            if raw == "":
                break
            output.put(raw.strip())
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            output.put(None)
        except Exception:  # noqa: BLE001
            pass
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass


def _drain_optional(stream) -> None:
    try:
        while stream is not None and stream.readline():
            pass
    except Exception:  # noqa: BLE001
        pass


def run_login_worker(
    spec: LoginTask,
    *,
    coordinator: LoginCoordinator,
    state_path: Path | None = None,
    ledger_path: Path | None = None,
    browser_script: Path | None = None,
    browser_argv: list[str] | None = None,
    maintenance_lock_path: Path | None = None,
    provider_factory: Callable[[], core.CnncAuthProvider] | None = None,
    popen_factory: Callable[..., subprocess.Popen] = subprocess.Popen,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    startup_budget: float = 30.0,
    user_wait_seconds: float = 15 * 60.0,
    heartbeat_interval: float = 2.0,
    poll_interval: float = 0.05,
    lock_wait_seconds: float = 15.0,
) -> int:
    """Run one owned worker; all dependencies are injectable for offline tests."""

    owner_kwargs = {
        "attempt_id": spec.attempt_id,
        "generation": spec.generation,
        "lease_id": spec.lease_id,
    }
    try:
        create_time = psutil.Process(os.getpid()).create_time()
    except Exception:  # noqa: BLE001
        create_time = 0.0
    worker_lock = ProcessLock(coordinator.worker_lock_path)
    try:
        worker_lock.acquire(
            owner={
                "pid": os.getpid(),
                "process_create_time": create_time,
                "command": "cnnc-login-worker",
                **owner_kwargs,
            }
        )
    except LeaseUnavailable:
        _emit("LOGIN_WORKER_ALREADY_OWNED")
        return 5

    stop_heartbeat = threading.Event()
    stale = threading.Event()

    def heartbeat_loop() -> None:
        while not stop_heartbeat.wait(max(0.05, heartbeat_interval)):
            try:
                coordinator.heartbeat(**owner_kwargs)
            except StaleLoginTask:
                stale.set()
                return
            except Exception:  # noqa: BLE001 - temporary metadata contention
                continue

    heartbeat_thread = threading.Thread(
        target=heartbeat_loop, name="cnnc-login-heartbeat", daemon=True
    )
    child: subprocess.Popen | None = None
    provider: core.CnncAuthProvider | None = None
    try:
        try:
            coordinator.attach_worker(
                **owner_kwargs,
                pid=os.getpid(),
                process_create_time=create_time,
            )
        except StaleLoginTask:
            _emit("LOGIN_WORKER_STALE")
            return 5
        heartbeat_thread.start()
        if browser_argv is None:
            script = Path(browser_script or (ROOT / "scripts" / "cnnc_auth_browser.py"))
            profile_root = coordinator.state_dir / "profiles" / spec.attempt_id
            if profile_root.drive.lower() != "e:":
                _emit("LOGIN_PROFILE_NOT_E_DRIVE")
                coordinator.finish_without_publish(
                    **owner_kwargs, state=FAILED, reason="PROFILE_NOT_E_DRIVE"
                )
                return 1
            command = [
                sys.executable,
                "-u",
                "-B",
                str(script),
                "login",
                "--isolated-profile-root",
                str(profile_root),
            ]
        else:
            command = list(browser_argv)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        try:
            child = popen_factory(
                command,
                cwd=str(ROOT),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception:  # noqa: BLE001
            coordinator.finish_without_publish(
                **owner_kwargs, state=FAILED, reason="BROWSER_LAUNCH_FAILED"
            )
            _emit("LOGIN_BROWSER_LAUNCH_FAILED")
            return 1
        output: "queue.Queue[str | None]" = queue.Queue()
        threading.Thread(
            target=_reader, args=(child.stdout, output), daemon=True
        ).start()
        # stderr is drained on a thread and never echoed with raw browser text.
        threading.Thread(
            target=_drain_optional, args=(child.stderr,), daemon=True
        ).start()
        started = monotonic()
        waiting_since: float | None = None
        token: str | None = None
        ready = False
        exited_code: int | None = None
        sent_focus = 0
        focus_deadline = 0.0
        while True:
            try:
                line = output.get(timeout=poll_interval)
            except queue.Empty:
                line = ""
            if line is None:
                exited_code = child.poll()
                if exited_code is None:
                    exited_code = 0
            elif line == "LOGIN_WINDOW_READY":
                if not ready:
                    try:
                        coordinator.transition(**owner_kwargs, to_state=WAITING_USER)
                    except LoginCoordinatorError:
                        _stop_owned_child(child)
                        return 5
                    ready = True
                    waiting_since = monotonic()
            elif line.startswith("FOCUS_RESULT "):
                fields = line.split()
                if len(fields) == 3 and fields[1] == str(sent_focus) and focus_deadline:
                    try:
                        coordinator.record_foreground_result(
                            **owner_kwargs, seq=sent_focus, success=fields[2] == "OK"
                        )
                    except StaleLoginTask:
                        pass
                    focus_deadline = 0.0
            elif line.startswith("AT="):
                token = line[3:].strip()
            elif line:
                # Browser output can contain profile paths but never credentials;
                # the worker emits fixed status codes only.
                pass

            task_view = coordinator.read_view().get("task") or {}
            if (
                task_view.get("attempt_id") != spec.attempt_id
                or task_view.get("generation") != spec.generation
            ):
                _stop_owned_child(child)
                return 5
            seq = int(task_view.get("foreground_requested_seq") or 0)
            if ready and not token and seq > sent_focus and not task_view.get("cancel_requested_seq"):
                sent_focus = seq
                focus_deadline = monotonic() + 6.0
                try:
                    child.stdin.write(f"FOCUS {seq}\n")
                    child.stdin.flush()
                except (OSError, ValueError, AttributeError):
                    focus_deadline = monotonic()
            if focus_deadline and monotonic() >= focus_deadline:
                try:
                    coordinator.record_foreground_result(**owner_kwargs, seq=sent_focus, success=False)
                except StaleLoginTask:
                    pass
                focus_deadline = 0.0
            if task_view.get("cancel_requested_seq"):
                _stop_owned_child(child)
                try:
                    coordinator.acknowledge_cancel(**owner_kwargs)
                except StaleLoginTask:
                    pass
                _emit("LOGIN_WORKER_CANCELLED")
                return 130
            now = monotonic()
            if token is not None:
                break
            if stale.is_set():
                _stop_owned_child(child)
                return 5
            if not ready and now - started >= startup_budget:
                _stop_owned_child(child)
                try:
                    coordinator.finish_without_publish(
                        **owner_kwargs, state=FAILED, reason="STARTUP_TIMEOUT"
                    )
                except StaleLoginTask:
                    pass
                _emit("LOGIN_STARTUP_TIMEOUT")
                return 1
            if (
                ready
                and waiting_since is not None
                and now - waiting_since >= user_wait_seconds
            ):
                _stop_owned_child(child)
                try:
                    coordinator.finish_without_publish(
                        **owner_kwargs, state=FAILED, reason="USER_WAIT_TIMEOUT"
                    )
                except StaleLoginTask:
                    pass
                _emit("LOGIN_USER_WAIT_TIMEOUT")
                return 3
            if exited_code is not None and token is None and output.empty():
                # Let the browser print its final line before classifying close.
                try:
                    tail = output.get(timeout=max(0.05, poll_interval))
                except queue.Empty:
                    tail = None
                if isinstance(tail, str) and tail.startswith("AT="):
                    token = tail[3:].strip()
                    break
                try:
                    coordinator.finish_without_publish(
                        **owner_kwargs,
                        state=FAILED,
                        reason=(
                            "USER_CLOSED_WINDOW"
                            if ready
                            else "BROWSER_EXIT_BEFORE_READY"
                        ),
                    )
                except StaleLoginTask:
                    pass
                _emit("LOGIN_WINDOW_CLOSED_OR_FAILED")
                return 1

        # The token is in memory only.  Leave the user window open on success.
        if not ready:
            try:
                coordinator.transition(**owner_kwargs, to_state=VERIFYING)
            except LoginCoordinatorError:
                _stop_owned_child(child)
                return 5
        else:
            try:
                coordinator.transition(**owner_kwargs, to_state=VERIFYING)
            except LoginCoordinatorError:
                _stop_owned_child(child)
                return 5

        lock_path = Path(maintenance_lock_path or refresh.AUTH_MAINTENANCE_LOCK_PATH)
        maintenance_lock = ProcessLock(lock_path)
        deadline = monotonic() + max(0.0, lock_wait_seconds)
        while True:
            try:
                maintenance_lock.acquire(
                    owner={
                        "pid": os.getpid(),
                        "command": "login-and-recover",
                        "attempt_id": spec.attempt_id,
                        "generation": spec.generation,
                    }
                )
                break
            except LeaseUnavailable:
                current = coordinator.read_view().get("task") or {}
                if current.get("cancel_requested_seq"):
                    try:
                        coordinator.acknowledge_cancel(**owner_kwargs)
                    except StaleLoginTask:
                        pass
                    _emit("LOGIN_WORKER_CANCELLED")
                    return 130
                if monotonic() >= deadline:
                    try:
                        coordinator.finish_without_publish(
                            **owner_kwargs,
                            state=FAILED,
                            reason="AUTH_MAINTENANCE_BUSY",
                        )
                    except StaleLoginTask:
                        pass
                    _emit("LOGIN_MAINTENANCE_BUSY")
                    return 1
                sleep(max(0.02, poll_interval))
        try:
            if provider_factory is not None:
                provider = provider_factory()
            else:
                kwargs: dict[str, Any] = {}
                if state_path is not None:
                    kwargs["state_path"] = Path(state_path)
                if ledger_path is not None:
                    kwargs["ledger_path"] = Path(ledger_path)
                provider = core.CnncAuthProvider(**kwargs)
            expected_version = provider.current_credential_version()
            try:
                coordinator.begin_commit(
                    **owner_kwargs,
                    expected_credential_version=expected_version,
                )
            except (LoginCoordinatorError, StaleLoginTask):
                _emit("LOGIN_WORKER_STALE_AT_COMMIT")
                return 5

            def eligible() -> bool:
                try:
                    return coordinator.commit_still_eligible(
                        **owner_kwargs,
                        expected_credential_version=expected_version,
                    )
                except StaleLoginTask:
                    return False

            def state_written(version: str) -> None:
                # Called inside the provider state lock immediately after write.
                coordinator.mark_state_published(**owner_kwargs, published_version=version)

            evidence_task = {
                "attempt_id": spec.attempt_id,
                "generation": spec.generation,
                "scope_key": spec.scope_key,
            }
            try:
                provider.publish_manual_token(
                    token,
                    source="manual-portal-worker",
                    expected_credential_version=expected_version,
                    commit_guard=eligible,
                    after_state_written=state_written,
                    evidence_task=evidence_task,
                )
                published_version = str(
                    getattr(provider, "last_published_state_version", "") or ""
                )
                evidence_reader = getattr(
                    provider, "curl_sync_digests_for_publish", None
                )
                if callable(evidence_reader):
                    expected_digests = evidence_reader(
                        token,
                        expected_state_version=published_version,
                        task=evidence_task,
                    )
                else:
                    legacy_reader = getattr(
                        provider, "curl_sync_digests_from_backups", None
                    )
                    expected_digests = (
                        legacy_reader(token) if callable(legacy_reader) else {}
                    )
                if (
                    not isinstance(expected_digests, dict)
                    or not expected_digests
                    or set(expected_digests)
                    != {str(Path(path)) for path in provider.curl_files}
                ):
                    raise core.CnncAuthError(
                        core.CnncAuthStatus.CURL_SYNC_FAILED,
                        "严格同步核验缺少完整的内容摘要",
                    )
                synced, missing = refresh._verify_curl_sync(
                    token, provider.curl_files, expected_digests=expected_digests
                )
                if missing or not synced or provider.current_credential_version() != provider.last_published_state_version:
                    raise core.CnncAuthError(core.CnncAuthStatus.CURL_SYNC_FAILED, "严格同步核验未通过")
            except Exception as exc:  # noqa: BLE001
                last_version = str(
                    getattr(provider, "last_published_state_version", "") or ""
                )
                published_by_us = bool(last_version) and (
                    provider.current_credential_version() == last_version
                )
                if published_by_us:
                    current = coordinator.read_view().get("task") or {}
                    if not current.get("state_published"):
                        try:
                            coordinator.mark_state_published(**owner_kwargs)
                        except StaleLoginTask:
                            return 5
                    reason = (
                        "STATE_WRITTEN_CURL_SYNC_FAILED"
                        if isinstance(exc, core.CnncAuthError)
                        and exc.status == core.CnncAuthStatus.CURL_SYNC_FAILED
                        else "STATE_WRITTEN_AFTER_PUBLISH_ERROR"
                    )
                    try:
                        coordinator.record_sync_result(
                            **owner_kwargs, synced=False, reason=reason
                        )
                    except StaleLoginTask:
                        return 5
                    _emit("LOGIN_PARTIAL_STATE_WRITTEN")
                    return 4
                try:
                    coordinator.finish_without_publish(
                        **owner_kwargs,
                        state=FAILED,
                        reason=(
                            str(exc.status)
                            if isinstance(exc, core.CnncAuthError)
                            else type(exc).__name__
                        ),
                    )
                except StaleLoginTask:
                    return 5
                _emit("LOGIN_FAILED_BEFORE_STATE_WRITE")
                return 1
            try:
                coordinator.record_sync_result(**owner_kwargs, synced=True)
            except StaleLoginTask:
                return 5
            _emit("LOGIN_COMPLETED")
            return 0
        finally:
            maintenance_lock.release()
    finally:
        stop_heartbeat.set()
        if heartbeat_thread.is_alive():
            heartbeat_thread.join(timeout=2.0)
        if child is not None and child.poll() is None:
            # Success intentionally leaves the user's Chrome window; the
            # browser driver process normally exits by itself after AT=.
            if not getattr(provider, "last_curl_sync_status", None) and stale.is_set():
                _stop_owned_child(child)
        worker_lock.release()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--scope-key", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--generation", type=int, required=True)
    parser.add_argument("--lease-id", required=True)
    parser.add_argument("--auth-state-path", type=Path, default=None)
    parser.add_argument("--auth-ledger-path", type=Path, default=None)
    parser.add_argument("--maintenance-lock", type=Path, default=None)
    parser.add_argument("--startup-budget", type=float, default=30.0)
    parser.add_argument("--heartbeat-interval", type=float, default=2.0)
    parser.add_argument(
        "--login-and-recover", action="store_true",
        help="兼容旧启动参数名称；入口仍只运行新的协调者工作进程",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    coordinator = LoginCoordinator(args.state_root, scope_key=args.scope_key)
    spec = LoginTask(
        attempt_id=args.attempt_id,
        generation=args.generation,
        lease_id=args.lease_id,
        state_root=str(args.state_root),
        scope_key=args.scope_key,
        state=STARTING,
    )
    return run_login_worker(
        spec,
        coordinator=coordinator,
        state_path=args.auth_state_path,
        ledger_path=args.auth_ledger_path,
        maintenance_lock_path=args.maintenance_lock,
        startup_budget=args.startup_budget,
        heartbeat_interval=args.heartbeat_interval,
    )


if __name__ == "__main__":
    raise SystemExit(main())
