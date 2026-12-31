"""Process identity, durable worker receipts and deadline-bound pipe writes."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Event, Thread
import time

import psutil

from .license import probe_license_server


def matching_process(pid, create_time=None, *, executable=None):
    """Return the same process instance, preserving permission errors for the caller."""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        process = psutil.Process(pid)
        if create_time is not None and abs(process.create_time() - create_time) >= 0.00001:
            return None
        if executable and Path(process.exe()).resolve() != Path(executable).resolve():
            return None
        if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
            return process
    except psutil.NoSuchProcess:
        pass
    return None


def is_producer_alive(pid, create_time=None, *, executable=None) -> bool:
    """A live PID with a different creation time is a different producer."""
    try:
        return matching_process(pid, create_time, executable=executable) is not None
    except psutil.AccessDenied:
        # Lack of permission is not evidence that a producer has stopped.
        return True


def process_start_time(process):
    if os.name != 'nt':
        return psutil.Process(process.pid).create_time()
    # A short-lived worker may already have exited. Its owned handle still
    # identifies the original process even if the PID has been recycled.
    import ctypes as ct
    from ctypes import wintypes as wt

    times = (wt.FILETIME * 4)()
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    if not kernel.GetProcessTimes(wt.HANDLE(int(process._handle)), *(ct.byref(t) for t in times)):
        raise ct.WinError(ct.get_last_error())
    created = times[0]
    return ((created.dwHighDateTime << 32) | created.dwLowDateTime) / 1e7 - 11644473600


def flush_file(stream):
    stream.flush()
    if os.name == 'nt':
        import ctypes as ct
        import msvcrt

        kernel = ct.WinDLL('kernel32', use_last_error=True)
        if not kernel.FlushFileBuffers(ct.c_void_p(msvcrt.get_osfhandle(stream.fileno()))):
            raise ct.WinError(ct.get_last_error())
    else:
        os.fsync(stream.fileno())


def durable_write(path: Path, data: bytes):
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('xb') as stream:
        stream.write(data)
        flush_file(stream)
    os.replace(temporary, path)


def read_checkpoint(candidate: Path, token: str, revision: int, pid: int) -> dict:
    # The native writer flushes the temporary file before publishing this marker.
    receipt = json.loads(candidate.with_name('native-complete.json').read_bytes())
    if (not isinstance(receipt, dict) or receipt.get('checkpoint_complete') is not True
            or receipt.get('request') != token or receipt.get('revision') != revision
            or receipt.get('pid') != pid or receipt.get('bits') != 32 or receipt.get('dep_flags') != 0):
        raise ValueError('WORKSPACE_INCOMPLETE_CHECKPOINT')
    return receipt


def read_events(text, *, pid=None, desktop=None):
    events = [json.loads(line) for line in text.splitlines()]
    if not events or not all(isinstance(e, dict) for e in events) or events[-1].get('event') != 'complete':
        raise ValueError('NATIVE_CANDIDATE_INCOMPLETE: retain the snapshot and use a new request')
    hosts = [event for event in events if event.get('event') == 'host']
    if len(hosts) != 1:
        raise ValueError('NATIVE_PROTOCOL: expected one host')
    host = hosts[0]
    if (host.get('bits') != 32 or host.get('dep_flags') != 0 or not host.get('pid')
            or pid is not None and host['pid'] != pid
            or desktop is not None and host.get('desktop') != desktop):
        raise ValueError('NATIVE_PROTOCOL: invalid host identity')
    return host, events


def read_child_receipt(folder: Path, log_name: str, started: dict):
    """Use the durable final record or the independently flushed stdout after a crash."""
    final_file = folder / log_name
    final = {}
    if final_file.exists():
        final = json.loads(final_file.read_bytes())
        if final.get('timed_out') or final.get('returncode') != 0:
            raise ValueError('NATIVE_CHILD_FAILED: the producing child did not exit successfully')
        text = final['stdout']
    else:
        text = (folder / (log_name + '.stdout')).read_text(encoding='utf8')
    host, events = read_events(text, pid=started.get('pid', final.get('pid')),
                               desktop=started.get('desktop', final.get('desktop')))
    return host | {'original_exit_code': final.get('returncode')}, events


def child_failure(stderr: str, *, initializing=True, config=None):
    text = stderr.casefold()
    if 'desktop' in text:
        return 'PRIVATE_DESKTOP_FAILED: check creation and binding of the private desktop'
    # The COM host acknowledges desktop binding before loading its libraries.
    if 'initialization' in text or 'bas60.dll' in text or (initializing and not text.strip()):
        if not probe_license_server(config or {})['running']:
            return ('LICENSE_SERVER_UNAVAILABLE: no verified licence server or listener at '
                    '127.0.0.1:10001 during BAS60 initialization')
        detail = stderr.strip().splitlines()[0][:240] if text.strip() else 'no native host acknowledgement'
        return f'NATIVE_DLL_INIT_FAILED: check bas60.dll and module initialization ({detail})'
    return 'NATIVE_CHILD_FAILED'


def write_stdin_with_timeout(pipe, payload: bytes, timeout_seconds: float):
    """Cover short writes and flush with one deadline. Caller owns child teardown."""
    deadline = time.monotonic() + timeout_seconds
    done = Event()
    errors = []

    def write():
        try:
            remaining = memoryview(payload)
            while remaining:
                written = pipe.write(remaining)
                if not written:
                    raise BrokenPipeError('native pipe stopped accepting data')
                remaining = remaining[written:]
            pipe.flush()
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    if timeout_seconds <= 0:
        raise TimeoutError('NATIVE_STDIN_TIMEOUT')
    Thread(target=write, name='native-stdin', daemon=True).start()
    if not done.wait(max(0, deadline - time.monotonic())):
        raise TimeoutError('NATIVE_STDIN_TIMEOUT: worker did not drain input')
    if errors:
        raise errors[0]
