"""Ghostscript process ownership, stderr capture and recovery by exact command."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
from subprocess import Popen
import time

import psutil

from ..foundation import BridgeError, atomic_write_json, file_sha
from ..native_runtime.process import matching_process, process_start_time


def live_converter(folder,command):
    """Reconcile one exact command, including the small Popen/start-record gap."""
    started=folder/'process-start.json';process=None
    if started.exists():
        identity=json.loads(started.read_text(encoding='utf8'))
        if identity['command']!=command:raise BridgeError('EXPORT_CONVERSION_CHANGED')
        try:
            candidate = matching_process(identity['pid'], identity['start'], executable=command[0])
            if candidate is not None and candidate.cmdline() == command:
                process=candidate
        except psutil.NoSuchProcess:pass
        except psutil.AccessDenied as error:raise BridgeError('EXPORT_PROCESS_IDENTITY_UNAVAILABLE') from error
    else:
        # An interrupted parent may not yet have persisted Popen's PID. Match
        # only this owned attempt's complete argv; never act on a process name.
        for candidate in psutil.process_iter(['name']):
            if (candidate.info['name'] or '').casefold()!=Path(command[0]).name.casefold():continue
            try:
                if candidate.cmdline()==command and Path(candidate.exe()).resolve()==Path(command[0]).resolve():
                    if process is not None:raise BridgeError('EXPORT_PROCESS_IDENTITY_AMBIGUOUS')
                    process=candidate
            except (psutil.NoSuchProcess,psutil.AccessDenied):continue
    if process is not None and process.is_running():
        if time.time()-process.create_time()<=125:return {'pid':process.pid,'start':process.create_time(),'executable':process.exe()}
        process.terminate();process.wait(timeout=5)
        raise BridgeError('EXPORT_CONVERSION_TIMEOUT: exact owned converter stopped; candidate retained')
    return None


def execute(command,folder,target):
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/'stdout.txt').open('xb') as stdout,(folder/'stderr.txt').open('xb') as stderr:
        process=Popen(command,cwd=folder,stdout=stdout,stderr=stderr,creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            atomic_write_json(folder/'process-start.json',{'pid':process.pid,'start':process_start_time(process),'command':command})
        except BaseException:
            process.kill();process.wait();raise
        timed_out=False
        try:process.wait(timeout=120)
        except subprocess.TimeoutExpired:
            timed_out=True;process.kill();process.wait()
    result={'command':command,'pid':process.pid,'returncode':process.returncode,'timed_out':timed_out,
            'output_sha256':file_sha(target) if target.is_file() else None}
    atomic_write_json(folder/'process.json',result)
    if timed_out or process.returncode or not target.is_file():raise BridgeError('PLOT_EXPORT_FAILED: '+str(folder))
    return result
