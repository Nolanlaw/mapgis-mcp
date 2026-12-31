"""File identities for certified PE images and their small digest manifests."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import stat
import struct


def file_version(path: Path) -> tuple[str, int, int]:
    """Legacy call signature. These stat values alone never authorize reuse."""
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError(path)
    return str(path), info.st_mtime_ns, info.st_size


def _version(stream):
    info = os.fstat(stream.fileno())
    change = info.st_ctime_ns
    if os.name == 'nt':
        import ctypes as ct
        import msvcrt

        # Windows st_ctime is creation time. FILE_BASIC_INFO also has ChangeTime.
        basic = (ct.c_int64 * 5)()
        handle = ct.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
        if not ct.windll.kernel32.GetFileInformationByHandleEx(handle, 0, ct.byref(basic), ct.sizeof(basic)):
            raise ct.WinError()
        change = basic[3]
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, change


@contextmanager
def _snapshot(path):
    with open(path, 'rb') as stream:
        version = _version(stream)
        yield stream
        if version != _version(stream) or not os.path.samestat(os.fstat(stream.fileno()), os.stat(path)):
            raise OSError(f'NATIVE_BINARY_CHANGED: {path} changed while reading')


def binary_profile(path: str, mtime_ns=None, size=None) -> tuple[str, int, int]:
    # Hash the whole image, including middle sections, even on coarse clocks.
    # Read the PE fields and digest through the same open file description.
    with _snapshot(path) as stream:
        head = stream.read(64)
        machine = flags = 0
        if len(head) == 64 and head[:2] == b'MZ':
            stream.seek(struct.unpack_from('<I', head, 60)[0])
            pe = stream.read(96)
            if len(pe) == 96 and pe[:4] == b'PE\0\0':
                machine, flags = struct.unpack_from('<H88xH', pe, 4)
        stream.seek(0)
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return digest, machine, flags


def worker_digest(path: str, mtime_ns=None, size=None) -> str:
    with _snapshot(path) as stream:
        return json.loads(stream.read())['sha256']


def binary_identity(path: Path) -> tuple[str, str]:
    path = str(path.resolve(strict=True))
    return path, binary_profile(path)[0]
