"""Kill-on-close jobs for process trees owned by the native runtime."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import os
import subprocess
import uuid

import psutil


CREATE_SUSPENDED = 0x00000004


class JobGuard:
    """A private, non-inheritable job. Close also retires surviving descendants."""

    def __init__(self):
        self.job = None
        self.status = 'non_windows'
        if os.name != 'nt':
            return
        import win32job

        self.job = win32job.CreateJobObject(None, 'MapGISAgentWorker_' + uuid.uuid4().hex)
        try:
            kind = win32job.JobObjectExtendedLimitInformation
            limits = win32job.QueryInformationJobObject(self.job, kind)
            limits['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self.job, kind, limits)
            self.status = 'unassigned'
        except BaseException:
            self.close()
            raise

    def assign(self, process):
        if self.job is not None:
            import pywintypes
            import win32job

            handle = int(process._handle)
            try:
                win32job.AssignProcessToJobObject(self.job, handle)
                self.status = 'assigned'
            except pywintypes.error as exc:
                if exc.winerror != 5 or not win32job.IsProcessInJob(handle, None):
                    raise
                self.status = 'nested_job_denied'
        process.job_guarded = self.status == 'assigned'
        process.job_guard_status = self.status
        process._mapgis_guard = self

    def close(self):
        if self.job is not None:
            self.job.Close()
            self.job = None


@contextmanager
def guard_owned_process(process):
    """Also supports callers that already own a started Popen process."""
    existing = getattr(process, '_mapgis_guard', None)
    if existing is not None or process.poll() is not None:
        yield existing
        return
    guard = JobGuard()
    try:
        guard.assign(process)
        yield guard
    finally:
        guard.close()


def _resume(process):
    # Popen closes the primary thread handle. Before any user code runs the
    # suspended child has one thread. Never resume an ambiguous thread.
    import win32api
    import win32process

    threads = psutil.Process(process.pid).threads()
    if len(threads) != 1:
        raise RuntimeError('NATIVE_PROCESS_GUARD: ambiguous suspended thread')
    thread = win32api.OpenThread(0x0002, False, threads[0].id)  # THREAD_SUSPEND_RESUME
    try:
        if win32process.ResumeThread(thread) != 1:
            raise RuntimeError('NATIVE_PROCESS_GUARD: unexpected thread suspension count')
    finally:
        thread.Close()


def stop_owned_process(process):
    if process.poll() is None:
        process.kill()
        process.wait(timeout=5)


@contextmanager
def owned_process(args, *, popen=None, error_type=RuntimeError, **kwargs):
    """Acquire the job before spawning. No native initialization precedes assignment."""
    if os.name == 'nt':
        kwargs['creationflags'] = kwargs.get('creationflags', 0) | CREATE_SUSPENDED
    with ExitStack() as resources:
        try:
            guard = JobGuard()
        except Exception as exc:
            raise error_type(f'NATIVE_PROCESS_GUARD: cannot create job ({exc})') from exc
        resources.callback(guard.close)
        process = (popen or subprocess.Popen)(args, **kwargs)
        # Close the tree before draining/closing redirected handles on errors.
        if os.name == 'nt' and hasattr(getattr(process, '_handle', None), 'Close'):
            resources.callback(process._handle.Close)
        for name in ('stdin', 'stdout', 'stderr'):
            stream = getattr(process, name, None)
            if stream is not None:
                resources.callback(stream.close)
        resources.callback(stop_owned_process, process)
        try:
            guard.assign(process)
            if os.name == 'nt':
                _resume(process)
        except Exception as exc:
            raise error_type(f'NATIVE_PROCESS_GUARD: {exc}') from exc
        try:
            yield process
        finally:
            guard.close()
