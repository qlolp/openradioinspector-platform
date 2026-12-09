"""Offline difference of a period of a session archive from a baseline: Russian text or a JSON artifact checked against the archive."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from .archive_baseline import build_difference, increase_value, render_difference
from .archive_reader import ArchiveReader
from .conclusion_export import THRESHOLD_TEXT
from .intercept_export import read_envelope
from .occupancy_export import MAX_ARTIFACT_BYTES, readable_refusal
from .period_export import render_listings
from .report_text import SWEEPS, plural
from .sweep_settings import same_json

FORMAT = 'openradioinspector-baseline-difference'
DAMAGED = 'Некорректный артефакт отличий от эталона'
KEYS = ('source', 'increase_db', 'difference')
SOURCE_KEYS = ('session_id', 'stream_id', 'from', 'until', 'baseline_from', 'baseline_until', 'boundary', 'sweeps',
               'baseline_sweeps', 'record_sha256', 'baseline_sha256')
CARRIED = 'Артефакт отличий уже содержит сеанс, поток, эталон, наблюдение и прирост, повторно их задавать не нужно'
OTHER_SOURCE = 'Записанный источник не совпадает с архивом: запись эталона или наблюдения изменилась либо архив другой'
HEX = frozenset('0123456789abcdef')
NAMED = (('--session', 'session_id'), ('--increase', 'increase_db'))


def _require(condition, message=DAMAGED):
    if not condition:
        raise ValueError(message)


def parse_increase(text: str) -> float:
    """The least increase above the baseline: one plain decimal number of decibels."""
    if not THRESHOLD_TEXT.fullmatch(text):
        raise ValueError('Прирост задаётся одним числом в dB')
    return increase_value(float(text))


def _recorded(raw: bytes) -> dict:
    """The artifact read back: its shape and its source checked, the difference left to the recomputation."""
    artifact = read_envelope(raw, DAMAGED)
    _require(artifact['format'] == FORMAT, 'Нужен артефакт отличий от эталона')
    data = artifact['data']
    _require(type(data) is dict and tuple(sorted(data)) == tuple(sorted(KEYS)), DAMAGED)
    source = data['source']
    _require(type(source) is dict and tuple(sorted(source)) == tuple(sorted(SOURCE_KEYS)), DAMAGED)
    _require(all(isinstance(source[key], str) and source[key].strip() for key in ('session_id', 'stream_id')),
             DAMAGED)
    _require(all(source[key] is None or isinstance(source[key], str)
                 for key in ('from', 'until', 'baseline_from', 'baseline_until')), DAMAGED)
    _require(source['baseline_until'] is not None, DAMAGED)
    _require(type(source['boundary']) is int and source['boundary'] >= 0, DAMAGED)
    _require(all(type(source[key]) is int and source[key] >= 1 for key in ('sweeps', 'baseline_sweeps')), DAMAGED)
    _require(all(isinstance(source[key], str) and len(source[key]) == 64 and set(source[key]) <= HEX
                 for key in ('record_sha256', 'baseline_sha256')), DAMAGED)
    try:
        _require(increase_value(data['increase_db']) is not None, DAMAGED)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(DAMAGED) from exc
    return data


def from_archive(archive, artifact=None, **options) -> dict:
    """Return the difference with its source and its increase.

    Without ``artifact`` the baseline and the observation are read from the
    archive with the options of the command; without a stream the observation
    takes the stream the baseline recorded in, and without an end of its own
    the baseline ends where the observation begins. With ``artifact`` the source it
    recorded is read from the archive again, up to the recorded ordinal of
    arrival of a sweep; the artifact is rejected when either record or the
    recomputed difference disagrees with what it carries. The archive is
    opened read-only.
    """
    recorded = None if artifact is None else _recorded(artifact)
    # A caller of the library names the keys it needs; the command names all of them.
    options = {'session_id': None, 'stream_id': None, 'baseline_start': None, 'baseline_until': None, 'start': None,
               'until': None, 'increase_db': None, **options}
    if recorded is not None:
        # The artifact carries its session, periods, stream and increase: a second set would be ignored.
        _require(all(value is None for value in options.values()), CARRIED)
        source = recorded['source']
        options = {'session_id': source['session_id'], 'stream_id': source['stream_id'],
                   'baseline_start': source['baseline_from'], 'baseline_until': source['baseline_until'],
                   'start': source['from'], 'until': source['until'], 'increase_db': recorded['increase_db']}
    session_id, stream_id = options.get('session_id'), options.get('stream_id')
    # The observation begins where the baseline ends unless it is given a start of its own; a baseline without an
    # end of its own ends where the observation begins.
    baseline_until = options['baseline_until']
    start = baseline_until if options['start'] is None else options['start']
    if baseline_until is None:
        baseline_until = start
    until = options.get('until')
    with ArchiveReader(archive) as reader:
        boundary = recorded['source']['boundary'] if recorded is not None else reader.boundary(session_id)
        streams: list = []

        def baseline_items():
            for item in reader.period(session_id, boundary=boundary, stream_id=stream_id,
                                      start=options['baseline_start'], until=baseline_until):
                streams.append(item['stream_id'])
                yield item

        def observed_items():
            # Without a key the observation takes the stream the baseline recorded in: a period of its own could
            # name another, and the two have to be one stream.
            return reader.period(session_id, boundary=boundary, stream_id=stream_id or streams[0], start=start,
                                 until=until)

        difference = build_difference(baseline_items(), observed_items, options['increase_db'],
                                      baseline_start=options['baseline_start'],
                                      baseline_until=baseline_until, start=options.get('start'),
                                      until=options.get('until'), boundary=boundary)
    if recorded is not None:
        _require(same_json(difference['source'], recorded['source']), OTHER_SOURCE)
        _require(same_json(difference, recorded['difference']), 'Записанные отличия не совпадают с пересчитанными')
    return {'source': difference['source'], 'increase_db': difference['conditions']['increase_db'],
            'difference': difference}


def export_text(archive, artifact=None, **options) -> str:
    """Return the difference as text; the last line gives the sweeps of both periods and the hashes of both records."""
    loaded = from_archive(archive, artifact, **options)
    source = loaded['source']
    return (render_difference(loaded['difference'])
            + f"Источник: архив сеанса, эталон — {plural(source['baseline_sweeps'], *SWEEPS)}, наблюдение — "
            f"{plural(source['sweeps'], *SWEEPS)}, SHA-256 записи эталона: {source['baseline_sha256']}, "
            f"SHA-256 записи наблюдения: {source['record_sha256']}.\n")


def export_json(archive, artifact=None, **options) -> bytes:
    """Return the portable difference artifact, to be checked against the archive by this command again."""
    payload = {'format': FORMAT, 'format_version': 1, 'data': from_archive(archive, artifact, **options)}
    output = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    # The export is an input of this command again, so it has to pass the input size limit.
    _require(len(output) <= MAX_ARTIFACT_BYTES, 'JSON превышает 2 100 000 байт; сохраните текст или сузьте периоды')
    return output


def _read_file(path: Path) -> bytes:
    with path.open('rb') as source:
        raw = source.read(MAX_ARTIFACT_BYTES + 1)
    _require(len(raw) <= MAX_ARTIFACT_BYTES, 'Файл превышает 2 100 000 байт')
    return raw


def _payload(args) -> bytes:
    """The text or the JSON to write, from the archive alone or from the artifact checked against it."""
    options = {'session_id': args.session, 'stream_id': args.stream, 'baseline_start': args.baseline_from,
               'baseline_until': args.baseline_until, 'start': args.start, 'until': args.until,
               'increase_db': args.increase}
    if args.artifact is not None:
        _require(all(value is None for value in options.values()), CARRIED)
        artifact = _read_file(args.artifact)
    else:
        missing = [flag for flag, name in NAMED if options[name] is None]
        _require(not missing, 'Для отличий от эталона нужны ' + ', '.join(missing))
        artifact = None
    options.update(increase_db=None if args.increase is None else parse_increase(args.increase))
    if args.json:
        return export_json(args.archive, artifact, **options)
    return export_text(args.archive, artifact, **options).encode('utf-8')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Найти отличия наблюдения от эталона — той же записи до него — по архиву сеанса без доступа к прибору')
    parser.add_argument('archive', type=Path, help='архив сеансов SQLite; открывается только для чтения')
    parser.add_argument('artifact', type=Path, nargs='?',
                        help='артефакт отличий от эталона: сверить с архивом и вывести снова')
    parser.add_argument('--list', action='store_true',
                        help='перечислить сеансы и потоки архива с числом свипов и выйти')
    parser.add_argument('--session', metavar='ID', help='сеанс записи')
    parser.add_argument('--stream', metavar='ID',
                        help='поток записи; без ключа берётся поток, записавший свипы в эталон')
    parser.add_argument('--baseline-from', dest='baseline_from', metavar='TIME',
                        help='начало эталонного периода, ISO-8601 с зоной; без ключа — с начала записи')
    parser.add_argument('--baseline-until', dest='baseline_until', metavar='TIME',
                        help='конец эталонного периода, не включая; без ключа эталон кончается там, где начинается '
                         'наблюдение')
    parser.add_argument('--from', dest='start', metavar='TIME',
                        help='начало наблюдения, ISO-8601 с зоной; без ключа наблюдение начинается с конца эталона')
    parser.add_argument('--until', metavar='TIME', help='конец наблюдения, не включая')
    parser.add_argument('--increase', metavar='DB',
                        help='минимальный прирост уровня относительно эталона, dB, 0–120: отличие — не меньше него')
    parser.add_argument('--output', type=Path, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        if args.list:
            _require(args.artifact is None and args.output is None and not args.json
                     and all(value is None for value in (args.session, args.stream, args.baseline_from,
                                                         args.baseline_until, args.start, args.until,
                                                         args.increase)),
                     'С ключом --list другие ключи не задаются')
            with ArchiveReader(args.archive) as reader:
                print(render_listings(reader.listings()), end='')
            return 0
        _require(args.output is not None, 'Нужен --output: файл результата')
        payload = _payload(args)
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.baseline-', delete=False) as target:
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
