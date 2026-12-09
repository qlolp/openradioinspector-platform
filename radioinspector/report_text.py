"""Russian text of numbers, frequencies and identifiers for the offline reports.

A report is read by a person next to a terminal and may be pasted into a
document. So every number is printed exactly, or rounded away from the claim
it supports, and an identifier from a file is shown as a JSON string: it
cannot add a line of its own.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_EVEN
import json
import math
import re

from .occupancy_export import MAX_MESSAGE_CHARS

MAX_SHOWN_ID_CHARS = 80
MAX_SHOWN_SETTINGS_CHARS = 200
# Control characters of a shown text: written as their codes, never sent to a terminal as they are.
_CONTROL_TEXT = re.compile('[\x00-\x1f\x7f-\x9f]')
# Nouns in the three forms of a Russian count: 1 свип, 2 свипа, 5 свипов.
SWEEPS = ('свип', 'свипа', 'свипов')
SAMPLES = ('отсчёт', 'отсчёта', 'отсчётов')
BINS = ('частотный отсчёт', 'частотных отсчёта', 'частотных отсчётов')
TRANSMISSIONS = ('передача', 'передачи', 'передач')
OBJECTS = ('объект', 'объекта', 'объектов')
EVENTS = ('событие', 'события', 'событий')
# With «из» only one takes the genitive singular, like «не хватает» above: из 1 скачка, из 2 скачков.
HOPS = ('скачка', 'скачков', 'скачков')
# With «не хватает» the noun is in the genitive: 1 свипа, 2 свипов, 5 свипов.
LACKING = ('свипа', 'свипов', 'свипов')


def is_one(count: int) -> bool:
    """Whether a Russian count takes the form of one: 1, 21, 101, but not 11."""
    return count % 10 == 1 and count % 100 != 11


def plural(count: int, one: str, few: str, many: str) -> str:
    """A number with a Russian noun in the form of the count: 1 свип, 2 свипа, 5 свипов."""
    if is_one(count):
        word = one
    elif 2 <= count % 10 <= 4 and not 12 <= count % 100 <= 14:
        word = few
    else:
        word = many
    return f'{count} {word}'


def decimal_text(value: float) -> str:
    """A number as plain text, exact: six fractional digits when they read back as the same number."""
    if not math.isfinite(value):
        raise ValueError('Число отчёта должно быть конечным')
    if value == 0:
        value = 0.0
    text = f'{value:.6f}'
    if float(text) != value:
        return repr(value)
    return text.rstrip('0').rstrip('.')


def frequency_text(hz: int) -> str:
    """A frequency in whole hertz as text, exact, with the unit of its order: 100 Гц, 100.1 МГц."""
    for scale, unit in ((1_000_000_000, 'ГГц'), (1_000_000, 'МГц'), (1_000, 'кГц')):
        if hz >= scale:
            text = format(Decimal(hz) / scale, 'f')
            return (text.rstrip('0').rstrip('.') if '.' in text else text) + ' ' + unit
    return f'{hz} Гц'


def percent_text(share: float, rounding: str = ROUND_HALF_EVEN) -> str:
    """A share as a percent. A bound is rounded outwards, so the shown bracket still holds.

    The share is read by its shortest decimal: the digits of the binary
    expansion beyond it are noise, and rounding them outwards printed 27 % as
    27.01 %.
    """
    value = Decimal(repr(float(share))) * 100
    digits = '0.01' if not value or abs(value) >= Decimal('0.01') else '0.000001'
    text = format(value.quantize(Decimal(digits), rounding=rounding), 'f')
    return text.rstrip('0').rstrip('.') + ' %'


def shown(value: str) -> str:
    """An identifier as a JSON string: quoted, its control characters written as their codes.

    A long identifier is cut; the full one stays in the artifact.
    """
    limit = MAX_SHOWN_ID_CHARS + 16
    dumped = json.dumps(value, ensure_ascii=False)
    if len(dumped) > limit:
        cut = min(len(value), MAX_SHOWN_ID_CHARS)
        dumped = json.dumps(value[:cut] + '…', ensure_ascii=False)
        while cut > 0 and len(dumped) > limit:
            cut -= 1
            dumped = json.dumps(value[:cut] + '…', ensure_ascii=False)
    return dumped


def plain_text(value: str) -> str:
    """A short text from a file as it is, bounded and without raw control characters."""
    return _CONTROL_TEXT.sub(lambda found: f'\\x{ord(found[0]):02x}', value)[:MAX_MESSAGE_CHARS]


def settings_text(settings: dict) -> str:
    """The settings as JSON, or a note: a long configuration would fill the text."""
    text = json.dumps(settings, ensure_ascii=False, sort_keys=True)
    if len(text) > MAX_SHOWN_SETTINGS_CHARS:
        return f'не показаны: JSON настроек длиннее {MAX_SHOWN_SETTINGS_CHARS} символов'
    return text
