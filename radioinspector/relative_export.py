"""Offline period of a session archive against the local threshold of every sweep: Russian text or a JSON artifact."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from .archive_reader import ArchiveReader
from .conclusion_export import THRESHOLD_TEXT
from .intercept_export import read_envelope
from .occupancy_export import MAX_ARTIFACT_BYTES, readable_refusal
from .period_export import render_listings
from .relative_period import (
    DEFAULT_MARGIN_DB, DEFAULT_WINDOW_POINTS, build_relative, render_relative,
)
from .report_text import BINS, SWEEPS, decimal_text, plural
from .sweep_settings import same_json
from .sweep_threshold import validate_threshold_parameters

FORMAT = 'openradioinspector-relative-threshold'
DAMAGED = 'Некорректный артефакт относительного порога'
KEYS = ('source', 'window_points', 'margin_db', 'relative')
SOURCE_KEYS = ('session_id', 'stream_id', 'from', 'until', 'boundary', 'sweeps', 'record_sha256')
CARRIED = 'Артефакт относительного порога уже содержит сеанс, поток, период, окно и запас, повторно их задавать не нужно'
OTHER_SOURCE = 'Записанный источник не совпадает с архивом: запись периода изменилась либо архив другой'
HEX = frozenset('0123456789abcdef')
NAMED = (('--session', 'session_id'),)


def _require(condition, message=DAMAGED):
    if not condition:
        raise ValueError(message)


def parse_window(text: str) -> int:
    """The window of the local median: a whole odd number of points from 3 to 101."""
    if not (text.isascii() and text.isdigit()):
        raise ValueError('Окно задаётся целым числом точек')
    return validate_threshold_parameters(int(text), DEFAULT_MARGIN_DB)[0]


def parse_margin(text: str) -> float:
    """The margin over the local median: one plain decimal number of decibels."""
    if not THRESHOLD_TEXT.fullmatch(text):
        raise ValueError('Запас задаётся одним числом в dB')
    return validate_threshold_parameters(DEFAULT_WINDOW_POINTS, float(text))[1]


def _recorded(raw: bytes) -> dict:
    """The artifact read back: its shape and its source checked, the period left to the recomputation."""
    artifact = read_envelope(raw, DAMAGED)
    _require(artifact['format'] == FORMAT, 'Нужен артефакт относительного порога')
    data = artifact['data']
    _require(type(data) is dict and tuple(sorted(data)) == tuple(sorted(KEYS)), DAMAGED)
    source = data['source']
    _require(type(source) is dict and tuple(sorted(source)) == tuple(sorted(SOURCE_KEYS)), DAMAGED)
    _require(all(isinstance(source[key], str) and source[key].strip() for key in ('session_id', 'stream_id')),
             DAMAGED)
    _require(all(source[key] is None or isinstance(source[key], str) for key in ('from', 'until')), DAMAGED)
    _require(type(source['boundary']) is int and source['boundary'] >= 0, DAMAGED)
    _require(type(source['sweeps']) is int and source['sweeps'] >= 1, DAMAGED)
    _require(isinstance(source['record_sha256'], str) and len(source['record_sha256']) == 64
             and set(source['record_sha256']) <= HEX, DAMAGED)
    try:
        window, margin = validate_threshold_parameters(data['window_points'], data['margin_db'])
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(DAMAGED) from exc
    _require((window, margin) == (data['window_points'], data['margin_db']), DAMAGED)
    return data


def from_archive(archive, artifact=None, **options) -> dict:
    """Return the period against the local threshold with its source, its window and its margin.

    Without ``artifact`` the period is read from the archive with the options
    of the command; ``window_points`` and ``margin_db`` default to the first
    settings of the clients of the core. With ``artifact`` the source, the
    window and the margin it recorded are read from the archive again, up to
    the recorded ordinal of arrival of a sweep; the artifact is rejected when
    either the record or the recomputed period disagrees with what it carries.
    The archive is opened read-only.
    """
    recorded = None if artifact is None else _recorded(artifact)
    if recorded is not None:
        # The artifact carries its session, period, stream, window and margin: a second set would be ignored.
        _require(not any(value is not None for value in options.values()), CARRIED)
        source = recorded['source']
        options = {'session_id': source['session_id'], 'stream_id': source['stream_id'], 'start': source['from'],
                   'until': source['until'], 'window_points': recorded['window_points'],
                   'margin_db': recorded['margin_db']}
    else:
        # A caller of the library names the keys it needs; those it leaves out take the first settings of the core.
        options = {'session_id': None, 'stream_id': None, 'start': None, 'until': None,
                   'window_points': DEFAULT_WINDOW_POINTS, 'margin_db': DEFAULT_MARGIN_DB,
                   **{key: value for key, value in options.items() if value is not None}}
    window, margin = validate_threshold_parameters(options['window_points'], options['margin_db'])
    with ArchiveReader(archive) as reader:
        boundary = recorded['source']['boundary'] if recorded is not None else reader.boundary(options['session_id'])
        relative = build_relative(
            reader.period(options['session_id'], boundary=boundary, stream_id=options['stream_id'],
                          start=options['start'], until=options['until']),
            window_points=window, margin_db=margin, start=options['start'], until=options['until'], boundary=boundary)
    if recorded is not None:
        _require(same_json(relative['source'], recorded['source']), OTHER_SOURCE)
        _require(same_json(relative, recorded['relative']), 'Записанный период не совпадает с пересчитанным')
    return {'source': relative['source'], 'window_points': window, 'margin_db': margin, 'relative': relative}


def export_text(archive, artifact=None, **options) -> str:
    """Return the period as text; the last line gives the sweeps, the window, the margin and the hash of the record."""
    loaded = from_archive(archive, artifact, **options)
    source = loaded['source']
    return (render_relative(loaded['relative'])
            + f"Источник: архив сеанса, {plural(source['sweeps'], *SWEEPS)}, окно "
            f"{plural(loaded['window_points'], *BINS)} с запасом {decimal_text(loaded['margin_db'])} dB, SHA-256 "
            f"записи: {source['record_sha256']}.\n")


def export_json(archive, artifact=None, **options) -> bytes:
    """Return the portable artifact of the period, to be checked against the archive by this command again."""
    payload = {'format': FORMAT, 'format_version': 1, 'data': from_archive(archive, artifact, **options)}
    output = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    # The export is an input of this command again, so it has to pass the input size limit.
    _require(len(output) <= MAX_ARTIFACT_BYTES, 'JSON превышает 2 100 000 байт; сохраните текст или сузьте период')
    return output


def _read_file(path: Path) -> bytes:
    with path.open('rb') as source:
        raw = source.read(MAX_ARTIFACT_BYTES + 1)
    _require(len(raw) <= MAX_ARTIFACT_BYTES, 'Файл превышает 2 100 000 байт')
    return raw


def _payload(args) -> bytes:
    """The text or the JSON to write, from the archive alone or from the artifact checked against it."""
    options = {'session_id': args.session, 'stream_id': args.stream, 'start': args.start, 'until': args.until,
               'window_points': args.window_points, 'margin_db': args.margin_db}
    if args.artifact is not None:
        _require(all(value is None for value in options.values()), CARRIED)
        artifact = _read_file(args.artifact)
    else:
        missing = [flag for flag, name in NAMED if options[name] is None]
        _require(not missing, 'Для относительного порога нужны ' + ', '.join(missing))
        artifact = None
    options.update(window_points=None if args.window_points is None else parse_window(args.window_points),
                   margin_db=None if args.margin_db is None else parse_margin(args.margin_db))
    if args.json:
        return export_json(args.archive, artifact, **options)
    return export_text(args.archive, artifact, **options).encode('utf-8')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Найти за период архива сеанса, где уровень стоял выше порога своего свипа — локальной медианы '
                    'с запасом, — без доступа к прибору')
    parser.add_argument('archive', type=Path, help='архив сеансов SQLite; открывается только для чтения')
    parser.add_argument('artifact', type=Path, nargs='?',
                        help='артефакт относительного порога: сверить с архивом и вывести снова')
    parser.add_argument('--list', action='store_true',
                        help='перечислить сеансы и потоки архива с числом свипов и выйти')
    parser.add_argument('--session', metavar='ID', help='сеанс записи')
    parser.add_argument('--stream', metavar='ID',
                        help='поток записи; без ключа берётся единственный поток, записавший свипы в период')
    parser.add_argument('--from', dest='start', metavar='TIME',
                        help='начало периода, ISO-8601 с зоной; без ключа — с начала записи')
    parser.add_argument('--until', metavar='TIME', help='конец периода, не включая; без ключа — до конца записи')
    parser.add_argument('--window-points', dest='window_points', metavar='N',
                        help=f'окно локальной медианы, нечётное число отсчётов 3–101; без ключа — {DEFAULT_WINDOW_POINTS}')
    parser.add_argument('--margin-db', dest='margin_db', metavar='DB',
                        help=f'запас над локальной медианой, dB, 0–120; без ключа — {decimal_text(DEFAULT_MARGIN_DB)}')
    parser.add_argument('--output', type=Path, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        if args.list:
            _require(args.artifact is None and args.output is None and not args.json
                     and all(value is None for value in (args.session, args.stream, args.start, args.until,
                                                         args.window_points, args.margin_db)),
                     'С ключом --list другие ключи не задаются')
            with ArchiveReader(args.archive) as reader:
                print(render_listings(reader.listings()), end='')
            return 0
        _require(args.output is not None, 'Нужен --output: файл результата')
        payload = _payload(args)
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.relative-', delete=False) as target:
            temporary = target.name
            target.write(payload); target.flush(); os.fsync(target.fileno())
        try:
            os.link(temporary, args.output)
        except FileExistsError as exc:
            # The system text names the temporary file; the user needs the output path.
            raise ValueError(f'Не записываю: {args.output} уже существует; существующие файлы не заменяются') from exc
    except (OSError, ValueError) as exc:
        print(f'Ошибка экспорта: {readable_refusal(exc, DAMAGED)}', file=sys.stderr)
        return 2
    finally:
        if temporary is not None:
            os.unlink(temporary)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
