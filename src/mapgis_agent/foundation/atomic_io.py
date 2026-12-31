"""Durable file staging in the destination directory."""
import os
from pathlib import Path
import tempfile

from .serialization import json_text


def file_identity(path) -> tuple[int, int, int, int]:
    info = Path(path).stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def fsync_file(path):
    with Path(path).open("r+b") as stream:
        os.fsync(stream.fileno())


def atomic_write_bytes(path, data, *, fsync=True):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            if fsync:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)


def atomic_write_text(path, text, *, fsync=True):
    atomic_write_bytes(path, text.encode("utf-8"), fsync=fsync)


def atomic_write_json(path, value, *, fsync=True):
    atomic_write_text(path, json_text(value), fsync=fsync)
