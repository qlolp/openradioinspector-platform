"""Offline conclusion for an exported sweep window: Russian text or a verified JSON artifact."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

from .intercept_export import (
    FORMAT as INTERCEPT_FORMAT, OCCUPANCY_FORMAT, load_window, parse_durations, read_envelope,
)
from .observation_conclusion import build_conclusion, render_conclusion, threshold_value
from .occupancy_export import MAX_ARTIFACT_BYTES

FORMAT = 'openradioinspector-observation-conclusion'
THRESHOLD_TEXT = re.compile(r'-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')


def _require(condition, message='Некорректный или несогласованный артефакт заключения'):
    if not condition:
        raise ValueError(message)


def _same(recorded, recomputed) -> bool:
    """Equality of two JSON values: the order of object keys does not matter, the type of a number does."""
    def canonical(value):
        return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)
    return canonical(recorded) == canonical(recomputed)


def _envelope(data) -> bytes:
    return json.dumps({'format': INTERCEPT_FORMAT, 'format_version': 1, 'data': data},
                      ensure_ascii=False, allow_nan=False).encode('utf-8')


def _read(raw: bytes, durations_seconds, threshold_dbm) -> dict:
    artifact = read_envelope(raw)
    data = artifact['data']
    source = artifact['format']
    if source == FORMAT:
        # The conclusion carries its own durations and threshold: a second set would be ignored.
        _require(durations_seconds is None and threshold_dbm is None,
                 'Артефакт заключения уже содержит длительности и порог, повторно их задавать не нужно')
        _require(set(data) == {'window', 'threshold_dbm', 'conclusion'})
        # The window is an intercept artifact: it is checked the way that artifact is.
        window = load_window(_envelope(data['window']))
        threshold = threshold_value(data['threshold_dbm'])
        conclusion = build_conclusion(window, threshold)
        _require(_same(data['conclusion'], conclusion), 'Записанное заключение не совпадает с пересчитанным')
    elif source in (OCCUPANCY_FORMAT, INTERCEPT_FORMAT):
        if source == OCCUPANCY_FORMAT:
            _require(threshold_dbm is None, 'Выгрузка занятости уже содержит порог, повторно его задавать не нужно')
        window = load_window(raw, durations_seconds)
        threshold = (threshold_value(data['occupancy']['threshold_dbm']) if source == OCCUPANCY_FORMAT
                     else threshold_value(threshold_dbm))
        conclusion = build_conclusion(window, threshold)
    else:
        raise ValueError('Нужен экспорт окна занятости, границ перехвата или заключения')
    return {'window': window, 'threshold_dbm': threshold, 'conclusion': conclusion, 'source': source}


def _checked(raw: bytes, durations_seconds, threshold_dbm) -> dict:
    try:
        return _read(raw, durations_seconds, threshold_dbm)
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        # The refusals of the window arrive in Russian already; a damaged structure gives one line.
        raise ValueError('Некорректный артефакт заключения') from exc


def load_conclusion(raw: bytes, durations_seconds=None, threshold_dbm=None) -> dict:
    """Return the validated window with the threshold of its conclusion and the conclusion recomputed.

    Accepts an occupancy export: its recorded threshold, and it needs
    ``durations_seconds``. An intercept artifact brings its durations and takes
    the ``threshold_dbm``, or none. A conclusion artifact carries everything,
    takes no options and is rejected when the recorded conclusion disagrees with
    the recomputed one. The threshold comes back as a float or ``None``.
    """
    loaded = _checked(raw, durations_seconds, threshold_dbm)
    return dict(loaded['window'], threshold_dbm=loaded['threshold_dbm'], conclusion=loaded['conclusion'])


def export_text(raw: bytes, durations_seconds=None, threshold_dbm=None) -> str:
    """Return the conclusion as text; its last line names the source artifact and its SHA-256."""
    loaded = _checked(raw, durations_seconds, threshold_dbm)
    digest = hashlib.sha256(raw).hexdigest()
    return render_conclusion(loaded['conclusion']) + f"Источник: {loaded['source']}, SHA-256 {digest}.\n"


def export_json(raw: bytes, durations_seconds=None, threshold_dbm=None) -> bytes:
    """Return the portable conclusion artifact of a validated window."""
    loaded = _checked(raw, durations_seconds, threshold_dbm)
    payload = {
        'format': FORMAT, 'format_version': 1,
        'data': {'window': loaded['window'], 'threshold_dbm': loaded['threshold_dbm'],
                 'conclusion': loaded['conclusion']},
    }
    output = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    # The export is an input of this command again, so it has to pass the input size limit.
    _require(len(output) <= MAX_ARTIFACT_BYTES, 'JSON превышает 2 100 000 байт; сохраните текст или меньшее окно')
    return output


def parse_threshold(text: str) -> float:
    """A threshold is one plain decimal number, possibly negative."""
    if not THRESHOLD_TEXT.fullmatch(text):
        raise ValueError('Порог задаётся одним числом в dBm')
    value = float(text)
    if not math.isfinite(value):
        raise ValueError('Порог должен быть конечным числом dBm')
    return value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Составить заключение по окну наблюдения без доступа к прибору')
    parser.add_argument('input', type=Path)
    parser.add_argument('--output', type=Path, required=True, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--durations', help='длительности передачи в секундах через запятую, 1–16 различных значений; '
                        'нужны для выгрузки занятости')
    parser.add_argument('--threshold', metavar='DBM', help='порог в dBm для артефакта границ перехвата; выгрузка '
                        'занятости содержит свой порог, артефакт заключения — длительности и порог')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        durations = None if args.durations is None else parse_durations(args.durations)
        threshold = None if args.threshold is None else parse_threshold(args.threshold)
        with args.input.open('rb') as source:
            raw = source.read(MAX_ARTIFACT_BYTES + 1)
        payload = (export_json(raw, durations, threshold) if args.json
                   else export_text(raw, durations, threshold).encode('utf-8'))
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.conclusion-', delete=False) as target:
            temporary = target.name
            target.write(payload); target.flush(); os.fsync(target.fileno())
        try:
            os.link(temporary, args.output)
        except FileExistsError as exc:
            # The system text names the temporary file; the user needs the output path.
            raise ValueError(f'Не записываю: {args.output} уже существует; существующие файлы не заменяются') from exc
    except (OSError, ValueError) as exc:
        print(f'Ошибка экспорта: {exc}', file=sys.stderr)
        return 2
    finally:
        if temporary is not None:
            os.unlink(temporary)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
