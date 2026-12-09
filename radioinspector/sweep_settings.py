"""Strict JSON acquisition settings and archived measurement metadata."""
import json
from math import isfinite

from .sweep_comparison import SWEEP_METADATA_KEYS


def number(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def _valid_utf8(text: str) -> bool:
    try:
        text.encode('utf-8')
        return True
    except UnicodeEncodeError:
        return False


def json_value(value, nullable=False):
    if value is None:
        return nullable
    if type(value) is bool:
        return True
    if type(value) is str:
        return _valid_utf8(value)
    if type(value) in (int, float):
        return number(value)
    if isinstance(value, list):
        return all(json_value(item, nullable) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _valid_utf8(key) and json_value(item, nullable)
                   for key, item in value.items())
    return False


def _exact_typed_equal(left, right) -> bool:
    """Type-exact structural equality matching json.dumps(sort_keys=True) output."""
    if type(left) is not type(right):
        return False
    if type(left) in (str, bool, int) or left is None:
        return left == right
    if type(left) is float:
        # Distinguish -0.0 and +0.0 because json.dumps(-0.0) == '-0.0' != '0.0'.
        return left == right and (repr(left) == repr(right) if left == 0.0 else True)
    if type(left) is list:
        return len(left) == len(right) and all(_exact_typed_equal(a, b) for a, b in zip(left, right))
    if type(left) is dict:
        return left.keys() == right.keys() and all(_exact_typed_equal(left[k], right[k]) for k in left)
    return False


def _snapshot(value):
    if type(value) is dict:
        return {k: _snapshot(v) for k, v in value.items()}
    if type(value) is list:
        return [_snapshot(v) for v in value]
    return value


class SettingsKeyCache:
    """Bit-exact fast path for acquisition_settings + canonical JSON variant key across sweeps."""

    __slots__ = ('_recorded', '_key')

    def __init__(self) -> None:
        self._recorded: dict | None = None
        self._key: str = ''

    def key(self, settings) -> str:
        prev = self._recorded
        if prev is not None and isinstance(settings, dict):
            matched = 0
            ok = True
            for k, v in settings.items():
                if k in SWEEP_METADATA_KEYS:
                    if not json_value(v, nullable=True):
                        ok = False
                        break
                elif k in prev and _exact_typed_equal(v, prev[k]):
                    matched += 1
                else:
                    ok = False
                    break
            if ok and matched == len(prev):
                return self._key
        recorded = acquisition_settings(settings)
        dumped = json.dumps(recorded, sort_keys=True, ensure_ascii=False)
        self._recorded = _snapshot(recorded)
        self._key = dumped
        return dumped


def acquisition_settings(settings):
    if isinstance(settings, dict):
        recorded = {key: value for key, value in settings.items() if key not in SWEEP_METADATA_KEYS}
        if (recorded and json_value(recorded)
                and all(json_value(settings[key], nullable=True) for key in SWEEP_METADATA_KEYS if key in settings)):
            return recorded
    raise ValueError('Некорректные записанные настройки измерения')


def same_json(left, right):
    """JSON numeric equality never aliases booleans, including nested values."""
    if type(left) in (int, float) and type(right) in (int, float):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_json(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(same_json(a, b) for a, b in zip(left, right))
    return left == right
