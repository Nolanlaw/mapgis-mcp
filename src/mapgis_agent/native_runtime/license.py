"""Local licence daemon discovery. Only ensure_license_server may spawn it."""
from __future__ import annotations

import os
from pathlib import Path
import select
import socket
import subprocess
from threading import Lock
import time

import psutil


_license_pids: dict[str, tuple[int, float, float]] = {}
_pid_lock = Lock()
_start_lock = Lock()
_PID_TTL = 5.0
_ENDPOINT = ('127.0.0.1', 10001)


def port_ready(timeout: float = 0.04) -> bool:
    """Bound the loopback connect even when a local firewall drops packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setblocking(False)
            if sock.connect_ex(_ENDPOINT) == 0:
                return True
            _, writable, errors = select.select([], [sock], [sock], max(0, timeout))
            return bool(writable and not errors and sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0)
    except OSError:
        return False


def _identity(pid: int, path: Path) -> float | None:
    try:
        proc = psutil.Process(pid)
        created = proc.create_time()
        if (proc.name().casefold() == path.name.casefold()
                and Path(proc.exe()).resolve() == path and proc.is_running()):
            return created
    except (psutil.Error, OSError):
        pass
    return None


def find_running_license_server(exe_path: Path) -> int | None:
    path = exe_path.resolve()
    for proc in psutil.process_iter(['name']):
        if (proc.info.get('name') or '').casefold() == path.name.casefold():
            if _identity(proc.pid, path) is not None:
                return proc.pid
    return None


def license_pid(exe_path: Path, *, find=None) -> int | None:
    path = exe_path.resolve()
    key = os.path.normcase(str(path))
    with _pid_lock:
        cached = _license_pids.get(key)
        if cached:
            pid, created, checked_at = cached
            if time.monotonic() - checked_at < _PID_TTL and _identity(pid, path) == created:
                return pid
            del _license_pids[key]
        # A finder supplies a verified live PID. Never cache it if a fresh
        # process identity cannot be captured (including a vanished process).
        pid = (find or find_running_license_server)(path)
        if pid is not None:
            created = _identity(pid, path)
            if created is not None:
                _license_pids[key] = (pid, created, time.monotonic())
            elif find is None or find is find_running_license_server:
                return None
        return pid


def probe_license_server(config: dict, *, find=None) -> dict:
    """Read-only status, independent of permission to start a daemon."""
    raw = config.get('license_server_executable')
    path = Path(raw).resolve() if raw else None
    pid = license_pid(path, find=find) if path else None
    listening = port_ready()
    return {'configured': bool(path and path.is_file()), 'running': pid is not None or listening,
            'started': False, 'pid': pid, 'listening': listening, 'executable': str(path) if path else None}


def _launch(path, popen):
    startup = None
    if os.name == 'nt':
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 7  # SW_SHOWMINNOACTIVE
    flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    return popen([str(path)], cwd=str(path.parent), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, startupinfo=startup, creationflags=flags, close_fds=True)


def ensure_license_server(config: dict, *, wait_seconds: float = 3.0, find=None, popen=None) -> dict:
    """Serialize discovery, launch and readiness for the explicitly opted-in daemon."""
    raw = config.get('license_server_executable')
    path = Path(raw).resolve() if raw else None
    enabled = bool(config.get('auto_start_license_server') is True and path)
    status = {'configured': enabled, 'running': False, 'started': False, 'pid': None,
              'executable': str(path) if path else None}
    if not enabled:
        return status
    with _start_lock:
        pid = license_pid(path, find=find)
        if pid is not None:
            return dict(status, running=True, pid=pid)
        if not path.is_file():
            return dict(status, error='LICENSE_SERVER_UNAVAILABLE: configured executable missing')
        try:
            child = _launch(path, popen or subprocess.Popen)
        except OSError as exc:
            return dict(status, error=f'LICENSE_SERVER_UNAVAILABLE: {exc}')
        status.update(started=True, pid=child.pid)
        timeout = max(0.2, wait_seconds)
        deadline = time.monotonic() + timeout
        stable_since = None
        last_process = None
        while True:
            pid = license_pid(path, find=find)
            now = time.monotonic()
            if pid is not None:
                identity = (pid, _identity(pid, path))
                if identity != last_process:
                    stable_since = now
                last_process = identity
                if port_ready(min(0.04, deadline - now)) or now - stable_since >= min(1.0, timeout * 0.6):
                    return dict(status, pid=pid, running=True)
            else:
                last_process = None
                code = child.poll()
                if code is not None:
                    return dict(status, error=f'LICENSE_SERVER_UNAVAILABLE: daemon exited {code}')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return dict(status, error='LICENSE_SERVER_UNAVAILABLE: readiness timeout')
            time.sleep(min(0.08, remaining))
