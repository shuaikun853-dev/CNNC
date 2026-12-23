"""E-drive dashboard logging and a narrowly scoped local service watchdog."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import json
import logging
from logging.handlers import TimedRotatingFileHandler
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET


TASK_NAME = 'CNNC-Dashboard-ReadOnly'
HEALTH_TASK_NAME = 'CNNC-Dashboard-HealthCheck'
SCRIPT = Path(__file__).resolve()
ORIGIN = 'http://127.0.0.1:8765'
STARTUP_GRACE = 90
RECOVERY_COOLDOWN = 300


def e_path(value: Path) -> Path:
    path = Path(value).resolve()
    if path.drive.casefold() != 'e:':
        raise ValueError('dashboard paths must resolve to E:')
    return path


@dataclass(frozen=True)
class Config:
    repo_root: Path
    log_root: Path
    pythonw: Path

    def validate(self) -> None:
        for path in (self.repo_root, self.log_root, self.pythonw, SCRIPT):
            e_path(path)
        if not self.repo_root.is_dir() or not self.pythonw.is_file():
            raise ValueError('dashboard runtime or pythonw is unavailable')

    def arguments(self, mode: str) -> str:
        if mode not in ('serve', 'watchdog'):
            raise ValueError('unsupported dashboard mode')
        return (f'-B "{SCRIPT}" {mode} --repo-root "{self.repo_root}" '
                f'--log-root "{self.log_root}"')


def redact(text: str) -> str:
    for key, value in os.environ.items():
        if re.search(r'TOKEN|COOKIE|PASSWORD|SECRET|API_?KEY|CONNECTION_STRING', key, re.I) and len(value) >= 6:
            text = text.replace(value, '[REDACTED]')
    text = re.sub(
        r'''(?im)(["']?\b(?:authorization|cookie|set-cookie)["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\r\n]*)''',
        r'\1[REDACTED]', text,
    )
    text = re.sub(
        r'''(?ix)(["']?(?:access[-_]?token|refresh[-_]?token|token|api[-_]?key|password|passwd|secret|client_secret)["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;&}\]]+)''',
        r'\1[REDACTED]', text,
    )
    text = re.sub(r'(?i)([a-z][a-z0-9+.-]*://)[^/\s@]+@', r'\1[REDACTED]@', text)
    return re.sub(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', '[REDACTED JWT]', text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def make_logger(name: str, root: Path) -> logging.Logger:
    root = e_path(root)
    root.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f'dashboard_guard.{name}.{root}')
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = TimedRotatingFileHandler(root / f'{name}.log', when='midnight', backupCount=0, encoding='utf-8')
        handler.setFormatter(RedactingFormatter('%(asctime)s %(levelname)s %(message)s'))
        logger.addHandler(handler)
    return logger


def write_json(path: Path, value: dict) -> None:
    path = e_path(path)
    temporary = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('invalid dashboard state')
    for key in ('started_at', 'last_recovery_at'):
        if key in value:
            stamp = value[key]
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or not 0 <= stamp <= time.time() + 5:
                raise ValueError('invalid dashboard state timestamp')
    return value


@contextmanager
def process_lock(path: Path):
    import msvcrt

    path = e_path(path)
    with path.open('a+b') as stream:
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def probe_dashboard() -> tuple[bool, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(urllib.request.Request(ORIGIN + '/health', method='GET'), timeout=4) as response:
            health = json.loads(response.read(65536))
            if response.status != 200 or not isinstance(health, dict) or not (
                health.get('service') == 'cnnc-ops-agent'
                and health.get('readonly_mode') is True
                and health.get('db_connected') is False
                and health.get('status') in ('ok', 'degraded')
            ):
                return False, 'HEALTH_IDENTITY'
        with opener.open(urllib.request.Request(ORIGIN + '/dashboard/', method='GET'), timeout=4) as response:
            page = response.read(262144)
            if response.status != 200 or b'business-date-picker' not in page or b'/dashboard/static/app.js' not in page:
                return False, 'PAGE_IDENTITY'
        return True, 'OK'
    except (OSError, ValueError, urllib.error.URLError) as exc:
        return False, type(exc).__name__


def task_matches(xml: bytes | str, config: Config) -> bool:
    ns = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}
    task = ET.fromstring(xml)
    actions = task.find('t:Actions', ns)
    if actions is None or len(actions) != 1 or actions[0].tag != f'{{{ns["t"]}}}Exec':
        return False
    action = actions[0]
    return (
        task.findtext('t:Settings/t:Enabled', 'true', ns).lower() == 'true'
        and action.findtext('t:Command', '', ns).casefold() == str(config.pythonw).casefold()
        and action.findtext('t:Arguments', '', ns) == config.arguments('serve')
        and Path(action.findtext('t:WorkingDirectory', '', ns)).resolve() == config.repo_root.resolve()
    )


def scheduler_command(arguments: list[str]) -> subprocess.CompletedProcess:
    executable = str(Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32/schtasks.exe')
    env = {**os.environ, 'TEMP': 'E:\\CodexData\\temp', 'TMP': 'E:\\CodexData\\temp', 'PYTHONDONTWRITEBYTECODE': '1'}
    return subprocess.run([executable, *arguments], capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW, env=env)


def read_task_xml() -> str:
    result = scheduler_command(['/Query', '/TN', TASK_NAME, '/XML'])
    if result.returncode:
        raise RuntimeError('dashboard scheduled task unavailable')
    raw = result.stdout
    # schtasks can declare UTF-16 while emitting console-codepage bytes.
    if raw.startswith((b'\xff\xfe', b'\xfe\xff', b'<\x00')):
        return raw.decode('utf-16')
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw.decode('oem')


def run_task_command(verb: str) -> int:
    if verb not in ('/End', '/Run'):
        raise ValueError('only the dashboard task may be stopped or started')
    return scheduler_command([verb, '/TN', TASK_NAME]).returncode


def port_open() -> bool:
    try:
        with socket.create_connection(('127.0.0.1', 8765), timeout=1):
            return True
    except OSError:
        return False


def wait_port_closed() -> bool:
    for _ in range(20):
        if not port_open():
            return True
        time.sleep(0.5)
    return False


def watchdog(config: Config) -> int:
    config.validate()
    logger = make_logger('watchdog', config.log_root)
    with process_lock(config.log_root / 'watchdog.lock') as acquired:
        if not acquired:
            return 0
        try:
            state_path = config.log_root / 'watchdog_state.json'
            state = read_json(state_path)

            def record(status: str, **fields) -> None:
                changed = state.get('status') != status
                state.update(status=status, last_checked_at=time.time(), **fields)
                write_json(state_path, state)
                if changed or status not in ('HEALTHY', 'STARTUP_GRACE', 'RECOVERY_COOLDOWN'):
                    logger.info('%s %s', status, json.dumps(fields, ensure_ascii=True))

            healthy, reason = probe_dashboard()
            if healthy:
                record('HEALTHY')
                return 0
            time.sleep(2)
            healthy, reason = probe_dashboard()
            if healthy:
                record('HEALTHY')
                return 0
            if not task_matches(read_task_xml(), config):
                record('TASK_IDENTITY_MISMATCH')
                return 4
            started = read_json(config.log_root / 'service_start.json').get('started_at', 0)
            now = time.time()
            if 0 <= now - started < STARTUP_GRACE:
                record('STARTUP_GRACE', reason=reason)
                return 0
            if now - state.get('last_recovery_at', 0) < RECOVERY_COOLDOWN:
                record('RECOVERY_COOLDOWN', reason=reason)
                return 0
            record('RECOVERY_STARTED', reason=reason, last_recovery_at=now)
            stop_code = run_task_command('/End')
            if not wait_port_closed():
                record('PORT_STILL_IN_USE', stop_code=stop_code)
                return 4
            # Revalidate after stopping: never launch a changed task action.
            if not task_matches(read_task_xml(), config):
                record('TASK_IDENTITY_MISMATCH')
                return 4
            start_code = run_task_command('/Run')
            if start_code:
                record('START_FAILED', start_code=start_code)
                return 4
            deadline = time.monotonic() + 50
            while time.monotonic() < deadline:
                healthy, reason = probe_dashboard()
                if healthy:
                    record('RECOVERED')
                    return 0
                time.sleep(2)
            record('RECOVERY_PENDING', reason=reason)
            return 2
        except Exception:
            logger.exception('WATCHDOG_ERROR; no further recovery action')
            return 4


class LogStream:
    encoding = 'utf-8'

    def __init__(self, logger: logging.Logger, level: int):
        self.logger = logger
        self.level = level
        self.buffer = ''
        self.lock = threading.RLock()

    def write(self, text: str) -> int:
        with self.lock:
            self.buffer += text
            while '\n' in self.buffer:
                line, self.buffer = self.buffer.split('\n', 1)
                if line.strip():
                    self.logger.log(self.level, line.rstrip())
        return len(text)

    def flush(self) -> None:
        with self.lock:
            if self.buffer.strip():
                self.logger.log(self.level, self.buffer.rstrip())
            self.buffer = ''
            for handler in self.logger.handlers:
                handler.flush()

    def isatty(self) -> bool:
        return False


def serve(config: Config) -> int:
    config.validate()
    temporary = e_path(Path('E:/CodexData/temp'))
    temporary.mkdir(parents=True, exist_ok=True)
    os.environ.update(TEMP=str(temporary), TMP=str(temporary), PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
    sys.dont_write_bytecode = True
    os.chdir(config.repo_root)
    sys.path.insert(0, str(config.repo_root))
    logger = make_logger('service', config.log_root)
    root = logging.getLogger()
    root.handlers[:] = logger.handlers
    root.setLevel(logging.INFO)
    for name in ('uvicorn', 'uvicorn.error', 'uvicorn.access'):
        logging.getLogger(name).handlers.clear()
        logging.getLogger(name).propagate = True
    previous_streams = sys.stdout, sys.stderr
    previous_thread_hook = threading.excepthook
    sys.stdout, sys.stderr = LogStream(logger, logging.INFO), LogStream(logger, logging.ERROR)
    threading.excepthook = lambda args: logger.error('THREAD_EXCEPTION', exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    code = 0
    try:
        with process_lock(config.log_root / 'service.lock') as acquired:
            if not acquired:
                logger.error('SERVICE_ALREADY_RUNNING')
                return 1
            write_json(config.log_root / 'service_start.json', {'pid': os.getpid(), 'started_at': time.time()})
            logger.info('SERVICE_STARTING pid=%s origin=%s', os.getpid(), ORIGIN)
            import uvicorn

            reminder_service = None
            try:
                # Explicit interactive serve lifecycle only: import/watchdog/GET/
                # scheduled probes never reach this block and start no dialog.
                from app.services.cnnc_login_reminder import start_login_reminder_service

                reminder_service = start_login_reminder_service()
                logger.info(
                    'LOGIN_REMINDER_%s',
                    'STARTED' if reminder_service is not None else 'OWNER_ALREADY_ACTIVE',
                )
            except Exception:  # noqa: BLE001 - reminder failure never blocks dashboard
                logger.exception('LOGIN_REMINDER_START_FAILED')
            try:
                uvicorn.run('app.main:app', host='127.0.0.1', port=8765, log_config=None, access_log=False)
            finally:
                if reminder_service is not None:
                    try:
                        reminder_service.stop()
                    except Exception:  # noqa: BLE001
                        logger.exception('LOGIN_REMINDER_STOP_FAILED')
    except BaseException:
        code = 1
        logger.exception('SERVICE_EXCEPTION')
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        logger.info('SERVICE_EXIT code=%s', code)
        sys.stdout, sys.stderr = previous_streams
        threading.excepthook = previous_thread_hook
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('describe', 'serve', 'watchdog'))
    parser.add_argument('--repo-root', required=True, type=Path)
    parser.add_argument('--log-root', required=True, type=Path)
    args = parser.parse_args()
    config = Config(e_path(args.repo_root), e_path(args.log_root), Path(sys.executable).with_name('pythonw.exe').resolve())
    config.validate()
    if args.mode == 'describe':
        print(json.dumps({'executable': str(config.pythonw), 'serve_arguments': config.arguments('serve'), 'watchdog_arguments': config.arguments('watchdog')}))
        return 0
    return serve(config) if args.mode == 'serve' else watchdog(config)


if __name__ == '__main__':
    raise SystemExit(main())
