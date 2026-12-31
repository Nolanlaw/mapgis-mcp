"""Structured redaction and leak checks for MapPlan evidence bundles."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math
import os
import re
from secrets import randbelow

from ..foundation import BridgeError


_DEFAULT_SENSITIVE = frozenset({'api_key', 'authorization', 'cookie', 'credential', 'password', 'secret',
                                'token', 'access_token', 'refresh_token'})
_PATH = re.compile(r'(?i)(?:\b[A-Z]:[\\/]|[\\/]{2}[^\\/\s]+[\\/]|file://|(?<![\w:/])/(?![/\s]))')
_NUMBER = r'[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?'
_TEXT_COORDINATES = re.compile(rf'[\[(]\s*{_NUMBER}(?:\s+|\s*,\s*){_NUMBER}\s*[\])]')
_XY = {'coords', 'coordinates', 'centroid', 'center', 'anchor', 'xy', 'location'}
_BOUNDS = {'bounds', 'bbox', 'spatial_bounds', 'refresh_region', 'native_bounds', 'native_bbox'}
_MASKED = '[REDACTED]'


@dataclass(frozen=True)
class RedactionPolicy:
    hide_paths: bool = True
    translate_coordinates: bool = True
    coordinate_offset: tuple[float, float] | None = None
    sensitive_fields: tuple[str, ...] = ()
    previews_are_redacted: bool = False

    def __post_init__(self):
        if any(type(value) is not bool for value in (self.hide_paths, self.translate_coordinates, self.previews_are_redacted)):
            raise BridgeError('FDR_REDACTION: policy switches must be boolean')
        if isinstance(self.sensitive_fields, str) or any(not isinstance(field, str) or not field.strip()
                                                         for field in self.sensitive_fields):
            raise BridgeError('FDR_REDACTION: sensitive_fields must name explicit fields')
        offset = self.coordinate_offset
        if offset is not None and (not self.translate_coordinates or len(offset) != 2 or
                                   not all(_numeric(v) for v in offset) or tuple(offset) == (0, 0)):
            raise BridgeError('FDR_REDACTION: use a finite nonzero coordinate translation')

    @property
    def fields(self):
        return _DEFAULT_SENSITIVE | {field.casefold() for field in self.sensitive_fields}


def _numeric(value):
    return type(value) in (int, float) and math.isfinite(value)


def _is_path(value):
    public = re.sub(r'https?://[A-Za-z0-9.-]+(?::\d+)?(?:[/#?][^\s"<>]*)?', '', value)
    return bool(_PATH.search(public))


class _Redactor:
    def __init__(self, policy: RedactionPolicy):
        self.policy = policy
        self.offset = policy.coordinate_offset
        self.path_ids = {}
        self.translated = 0

    def _path(self, value):
        if self.policy.hide_paths and _is_path(value):
            identity = value.replace('\\', '/').casefold() if os.name == 'nt' else value
            return self.path_ids.setdefault(identity, f'[PATH_{len(self.path_ids)+1:04}]')
        return value

    def _translate(self, values, box=False):
        if not self.policy.translate_coordinates:
            return list(values)
        if self.offset is None:
            self.offset = tuple(round(values[i], 2) + (randbelow(1_000_000) + 100_000) / 100
                                for i in range(2))
            if self.offset == (0, 0):
                self.offset = (377., 617.)
        count = 4 if box else 2
        self.translated += 1
        return [float(Decimal(str(value)) - Decimal(str(self.offset[i % 2]))) if i < count else value
                for i, value in enumerate(values)]

    def redact(self, value, field=''):
        if field in self.policy.fields:
            return _MASKED
        if isinstance(value, str):
            value = self._path(value)
            if self.policy.translate_coordinates:
                value = _TEXT_COORDINATES.sub('[COORDINATES_REDACTED]', value)
            return value
        if isinstance(value, dict):
            result = {self._path(key): self.redact(item, key.casefold()) for key, item in value.items()}
            pairs = {key.casefold(): key for key in value if key.casefold() in {'x', 'y'}}
            if (len(pairs) == 2 and not set(pairs).intersection(self.policy.fields)
                    and all(_numeric(value[pairs[key]]) for key in ('x', 'y'))):
                x, y = pairs['x'], pairs['y']
                result[x], result[y] = self._translate((value[x], value[y]))
            return result
        if isinstance(value, (list, tuple)):
            if field in _BOUNDS and len(value) == 4 and all(_numeric(v) for v in value):
                return self._translate(value, box=True)
            if field in _XY and 2 <= len(value) <= 4 and all(_numeric(v) for v in value):
                return self._translate(value)
            return [self.redact(item, field) for item in value]
        return value


def _assert_redacted(value, rules):
    if isinstance(value, str) and rules['hide_paths'] and _is_path(value):
        raise BridgeError('FDR_LEAK: absolute path in a managed member')
    if isinstance(value, str) and rules['translate_coordinates'] and _TEXT_COORDINATES.search(value):
        raise BridgeError('FDR_LEAK: unmasked coordinate text')
    if isinstance(value, dict):
        for key, item in value.items():
            _assert_redacted(key, rules)
            if key.casefold() in rules['masked_fields'] and item != _MASKED:
                raise BridgeError('FDR_LEAK: sensitive attribute value is not masked')
            _assert_redacted(item, rules)
    elif isinstance(value, list):
        for item in value:
            _assert_redacted(item, rules)
