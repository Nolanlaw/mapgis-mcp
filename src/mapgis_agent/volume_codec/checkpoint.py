"""Atomic on-disk records shared by both volume processes."""
from ..foundation import atomic_write_json


def save_checkpoint(path, record):
    atomic_write_json(path, record)
