"""Offline intercept bounds for an exported sweep window, with a verified CSV summary."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

from .contracts import Sweep, parse_time
from .occupancy_export import MAX_ARTIFACT_BYTES, readable_refusal
from .occupancy_export import parse_artifact as parse_occupancy_artifact
from .sweep_context import calculate_sweep_context, sweep_order_key, validate_context_request
from .sweep_intercept import MODELS, summarize_intercept, validate_intercept_request

FORMAT = 'openradioinspector-sweep-intercept'
OCCUPANCY_FORMAT = 'openradioinspector-sweep-occupancy'
MAX_CSV_BYTES = 16 * 1024 * 1024
DURATION_TEXT = re.compile(r'[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
_RUSSIAN_TEXT = re.compile('[А-Яа-яЁё]')


class _CSVBuffer(io.StringIO):
    """Bound repeated provenance fields as well as the input measurements."""
    def __init__(self):
        super().__init__(newline='')
        self.byte_count = 0

    def write(self, text):
        self.byte_count += len(text.encode('utf-8'))
        if self.byte_count > MAX_CSV_BYTES:
            raise ValueError('CSV превышает 16 MiB; используйте исходный JSON')
        return super().write(text)


def _require(condition, message='Некорректный или несогласованный артефакт окна'):
    if not condition:
        raise ValueError(message)


class _Damaged(Exception):
    """A refusal raised inside the JSON parser hooks, told apart from the parser's own errors."""


def _equal(a, b):
    if type(a) in (int, float) and type(b) in (int, float):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    return a == b


def _strict_json(raw: bytes):
    _require(len(raw) <= MAX_ARTIFACT_BYTES, 'Файл превышает 2 100 000 байт')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise _Damaged('Повторяющееся поле JSON')
            result[key] = value
        return result
    def reject(value):
        raise _Damaged('Неконечное число JSON')
    try:
        artifact = json.loads(raw.decode('utf-8'), object_pairs_hook=unique, parse_constant=reject)
        # A lone surrogate escape decodes but can never be written back as UTF-8 JSON.
        json.dumps(artifact, ensure_ascii=False).encode('utf-8')
    except UnicodeError as exc:
        raise ValueError('Артефакт должен быть корректным UTF-8') from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f'Артефакт должен быть корректным JSON (строка {exc.lineno}, столбец {exc.colno})') from exc
    except _Damaged as exc:
        raise ValueError(str(exc)) from exc
    except ValueError as exc:
        # The parser's own limits, such as an integer literal of more than 4300 digits.
        raise ValueError('Артефакт должен быть корректным JSON') from exc
    return artifact


def _rebuild_context(data: dict) -> dict:
    """Revalidate the recorded window and rebuild it with the shared core."""
    recorded = {key: value for key, value in data.items() if key not in ('durations_seconds', 'intercept')}
    request = dict(sweep_id=data['anchor_id'], **data['requested'])
    anchor_id, before, after = validate_context_request(request)
    _require(all(isinstance(data[k], str) and data[k].strip() for k in ('session_id', 'stream_id')))
    items = data['items']; grid = data['frequencies_hz']
    _require(type(data['points']) is int)
    for name in ('available', 'missing'):
        _require(isinstance(data[name], dict) and set(data[name]) == {'before', 'after'})
        _require(all(type(v) is int for v in data[name].values()))
    _require(isinstance(items, list) and 1 <= len(items) <= 33)
    _require(isinstance(grid, list) and 1 <= len(grid) <= 16384 and len(grid) * len(items) <= 131072)
    _require(all(type(f) is int and 0 <= f <= 9007199254740991 for f in grid))
    sweeps = []
    for item in items:
        _require(isinstance(item, dict) and isinstance(item['id'], str) and type(item['offset']) is int)
        _require(isinstance(item['levels'], list) and all(type(v) in (int, float) and math.isfinite(v) for v in item['levels']))
        sweeps.append(Sweep.from_dict(dict(item, session_id=data['session_id'], stream_id=data['stream_id'], frequencies_hz=grid)))
    ids = [s.id for s in sweeps]
    _require(len(set(ids)) == len(ids) and ids.count(anchor_id) == 1)
    _require(all(sweep_order_key(a) < sweep_order_key(b) for a, b in zip(sweeps, sweeps[1:])))
    pivot = ids.index(anchor_id)
    _require(pivot <= before and len(items) - pivot - 1 <= after)
    expected = calculate_sweep_context(data['session_id'], sweeps[pivot], sweeps[:pivot], sweeps[pivot + 1:], before=before, after=after)
    _require(_equal(recorded, expected))
    return expected


def _refusal(exc: ValueError) -> ValueError:
    """Return the refusal the user reads: in Russian and without an oversized field value.

    The shared core raises its own messages in Russian but passes system texts verbatim: the
    recursion guard, a float conversion. A field value is bounded and cleared of control
    characters by ``occupancy_export.readable_refusal``, for this command and for the occupancy
    one alike. A refusal of the occupancy check of an export arrives here already processed,
    and the function leaves it as it is: the rule is applied once on each path, so one file
    gives both commands one line.
    """
    if not _RUSSIAN_TEXT.search(str(exc)):
        return ValueError('Некорректный или несогласованный артефакт окна')
    return readable_refusal(exc, 'Некорректный или несогласованный артефакт окна')


def load_window(raw: bytes, durations_seconds=None) -> dict:
    """Return the validated window with durations and recomputed intercept estimates.

    Accepts a window exported as an occupancy or an intercept artifact. An
    occupancy export needs ``durations_seconds``; an intercept export already
    carries them, takes none, and is rejected when the recorded estimates
    disagree.
    """
    try:
        return _load(raw, durations_seconds)
    except ValueError as exc:
        refusal = _refusal(exc)
        if refusal is not exc:
            raise refusal from exc
        raise
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError('Некорректный артефакт окна') from exc


def read_envelope(raw: bytes, generic: str = 'Некорректный или несогласованный артефакт окна') -> dict:
    """Return the strictly parsed artifact envelope: ``format``, version 1 and an object of ``data``.

    Read by the commands that take an exported window and by those that nest
    a window inside another artifact. A spoiled shape is reported with ``generic``.
    """
    artifact = _strict_json(raw)
    _require(isinstance(artifact, dict) and set(artifact) == {'format', 'format_version', 'data'}, generic)
    _require(type(artifact['format_version']) is int and artifact['format_version'] == 1, generic)
    _require(isinstance(artifact['data'], dict), generic)
    return artifact


def envelope(data, fmt: str) -> bytes:
    """The envelope of format ``fmt`` around ``data``, to be checked by the command that reads it."""
    return json.dumps({'format': fmt, 'format_version': 1, 'data': data},
                      ensure_ascii=False, allow_nan=False).encode('utf-8')


def rebuilt_window(window: dict) -> dict:
    """The window the way an intercept artifact carries it: rebuilt by the core.

    An occupancy export keeps its recorded levels as written, whole numbers
    included. The artifacts built from a window carry the one the core rebuilds,
    so that an export of any origin reads back to the same bytes.
    """
    return load_window(envelope(window, FORMAT))


def _load(raw: bytes, durations_seconds) -> dict:
    artifact = read_envelope(raw)
    data = artifact['data']
    request = dict(sweep_id=data['anchor_id'], **data['requested'])
    if artifact['format'] == OCCUPANCY_FORMAT:
        data = parse_occupancy_artifact(raw)
        _require(durations_seconds is not None, 'Для экспорта занятости укажите длительности передачи')
        _, durations = validate_intercept_request(dict(request, durations_seconds=durations_seconds))
        context = {key: value for key, value in data.items() if key != 'occupancy'}
    elif artifact['format'] == FORMAT:
        # The durations are recorded next to their estimates: a second set would be ignored.
        _require(durations_seconds is None, 'Артефакт перехвата уже содержит длительности передачи, повторно их задавать не нужно')
        context = _rebuild_context(data)
        _, durations = validate_intercept_request(dict(request, durations_seconds=data['durations_seconds']))
    else:
        raise ValueError('Нужен экспорт окна занятости или границ перехвата')
    result = dict(context, durations_seconds=durations)
    result['intercept'] = summarize_intercept(context, durations)
    if artifact['format'] == FORMAT:
        _require(_equal(data, result), 'Записанные границы перехвата не совпадают с пересчитанными')
    return result


def _text(value):
    return 'unknown' if value is None else value


def export_csv(raw: bytes, durations_seconds=None) -> str:
    data = load_window(raw, durations_seconds)
    summary = data['intercept']
    out = _CSVBuffer()
    writer = csv.writer(out, lineterminator='\r\n')
    # IDs are JSON strings/arrays, so spreadsheet cells never begin with a formula.
    writer.writerow(['format_version', 'artifact_sha256', 'session_id_json', 'stream_id_json', 'anchor_id_json',
                     'source_ids_json', 'started_at_utc', 'ended_at_utc', 'complete', 'missing_before', 'missing_after',
                     'cycle_count', 'cycle_time_seconds', 'covered_time_seconds', 'covered_fraction',
                     'revisit_min_seconds', 'revisit_median_seconds', 'revisit_max_seconds',
                     'blind_median_seconds', 'blind_max_seconds',
                     'guaranteed_lower_seconds', 'guaranteed_sequential_seconds', 'guaranteed_upper_seconds',
                     'duration_seconds', *MODELS, 'detection_probability'])
    encoded = lambda value: json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    prefix = [1, hashlib.sha256(raw).hexdigest(), *(encoded(data[k]) for k in ('session_id', 'stream_id', 'anchor_id')),
              encoded([item['id'] for item in data['items']]),
              min((item['interval']['started_at'] for item in data['items']), key=parse_time),
              max((item['interval']['ended_at'] for item in data['items']), key=parse_time),
              str(data['complete']).lower(), data['missing']['before'], data['missing']['after'],
              summary['cycle_count'], summary['cycle_time_seconds'], summary['covered_time_seconds'],
              _text(summary['covered_fraction']),
              *(_text(summary['revisit_seconds'][name]) for name in ('min', 'median', 'max')),
              _text(summary['blind_seconds']['median']), _text(summary['blind_seconds']['max']),
              *(_text(summary['guaranteed_seconds'][model]) for model in MODELS)]
    for row in summary['intercept']:
        writer.writerow(prefix + [row['seconds'], *(_text(row[model]) for model in MODELS), 'unknown'])
    return out.getvalue()


def export_json(raw: bytes, durations_seconds=None) -> bytes:
    """Return the portable intercept artifact of a validated window."""
    payload = {'format': FORMAT, 'format_version': 1, 'data': load_window(raw, durations_seconds)}
    output = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    # The export is an input of this command again, so it has to pass the input size limit.
    _require(len(output) <= MAX_ARTIFACT_BYTES, 'JSON превышает 2 100 000 байт; экспортируйте CSV или меньшее окно')
    return output


def parse_durations(text: str) -> list[float]:
    """Split a comma-separated list; each item must be a plain decimal number."""
    parts = text.split(',')
    _require(all(part and DURATION_TEXT.fullmatch(part) for part in parts), 'Длительности задаются числами в секундах через запятую')
    return [float(part) for part in parts]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Оценить границы перехвата по экспорту окна свипов без доступа к прибору')
    parser.add_argument('input', type=Path)
    parser.add_argument('--output', type=Path, required=True, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--durations', help='длительности передачи в секундах через запятую, 1–16 различных значений; '
                        'нужны для выгрузки занятости, артефакт перехвата их уже содержит')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо CSV')
    args = parser.parse_args(argv)
    temporary = None
    try:
        durations = None if args.durations is None else parse_durations(args.durations)
        with args.input.open('rb') as source:
            raw = source.read(MAX_ARTIFACT_BYTES + 1)
        payload = export_json(raw, durations) if args.json else export_csv(raw, durations).encode('utf-8')
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.intercept-', delete=False) as target:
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
