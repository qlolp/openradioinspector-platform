"""Offline dossier of a candidate frequency of a session archive: Russian text or a JSON artifact checked against the archive."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

from .archive_reader import ArchiveReader
from .candidate_dossier import build_dossier, frequency_value, render_dossier
from .conclusion_export import parse_threshold
from .intercept_export import read_envelope
from .journal_export import parse_gap
from .observation_conclusion import threshold_value
from .occupancy_export import MAX_ARTIFACT_BYTES, readable_refusal
from .period_export import render_listings
from .report_text import SWEEPS, plural
from .session_journal import gap_microseconds
from .sweep_settings import same_json

FORMAT = 'openradioinspector-candidate-dossier'
DAMAGED = 'Некорректный артефакт карточки кандидата'
KEYS = ('source', 'frequency_hz', 'threshold_dbm', 'max_gap_seconds', 'dossier')
SOURCE_KEYS = ('session_id', 'stream_id', 'from', 'until', 'boundary', 'sweeps', 'frequency_hz', 'record_sha256')
CARRIED = 'Артефакт карточки кандидата уже содержит сеанс, период, частоту, порог и порог разрыва, повторно их задавать не нужно'
OTHER_SOURCE = 'Записанный источник не совпадает с архивом: запись периода изменилась или архив другой'
HEX = frozenset('0123456789abcdef')
NAMED = (('--session', 'session_id'), ('--frequency', 'frequency_hz'), ('--threshold', 'threshold_dbm'))
DIGITS = re.compile(r'[0-9]+')


def _require(condition, message=DAMAGED):
    if not condition:
        raise ValueError(message)


def parse_frequency(text: str) -> int:
    """The candidate frequency as one row of digits: whole hertz, a point of the grid."""
    if not DIGITS.fullmatch(text):
        raise ValueError('Частота задаётся целым числом герц')
    return int(text)


def _recorded(raw: bytes) -> dict:
    """The artifact read back: its shape and its source checked, the dossier left to the recomputation."""
    artifact = read_envelope(raw, DAMAGED)
    _require(artifact['format'] == FORMAT, 'Нужен артефакт карточки кандидата')
    data = artifact['data']
    _require(type(data) is dict and tuple(sorted(data)) == tuple(sorted(KEYS)), DAMAGED)
    source = data['source']
    _require(type(source) is dict and tuple(sorted(source)) == tuple(sorted(SOURCE_KEYS)), DAMAGED)
    _require(all(isinstance(source[key], str) and source[key].strip() for key in ('session_id', 'stream_id')),
             DAMAGED)
    _require(all(source[key] is None or isinstance(source[key], str) for key in ('from', 'until')), DAMAGED)
    _require(type(source['boundary']) is int and source['boundary'] >= 0, DAMAGED)
    _require(type(source['sweeps']) is int and source['sweeps'] >= 1, DAMAGED)
    digest = source['record_sha256']
    _require(isinstance(digest, str) and len(digest) == 64 and set(digest) <= HEX, DAMAGED)
    try:
        _require(source['frequency_hz'] == data['frequency_hz'], DAMAGED)
        _require(frequency_value(data['frequency_hz']) == source['frequency_hz'], DAMAGED)
        _require(threshold_value(data['threshold_dbm']) is not None, DAMAGED)
        gap = data['max_gap_seconds']
        _require(gap is None or gap_microseconds(gap) >= 1, DAMAGED)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(DAMAGED) from exc
    return data


def from_archive(archive, artifact=None, **options) -> dict:
    """Return the dossier with its source, frequency, threshold and rule of a break.

    Without ``artifact`` the period is read from the archive with the options
    of the command. With ``artifact`` the source it recorded is read from the
    archive again, up to the recorded ordinal of arrival of a sweep; the
    artifact is rejected when the record or the recomputed dossier disagrees
    with what it carries. The archive is opened read-only.
    """
    recorded = None if artifact is None else _recorded(artifact)
    if recorded is not None:
        # The artifact carries its session, period, frequency, threshold and rule: a second set would be ignored.
        _require(all(value is None for value in options.values()), CARRIED)
        source = recorded['source']
        options = {'session_id': source['session_id'], 'stream_id': source['stream_id'], 'start': source['from'],
                   'until': source['until'], 'frequency_hz': recorded['frequency_hz'],
                   'threshold_dbm': recorded['threshold_dbm'], 'max_gap_seconds': recorded['max_gap_seconds']}
    session_id, stream_id = options.get('session_id'), options.get('stream_id')
    start, until, gap = options.get('start'), options.get('until'), options.get('max_gap_seconds')
    with ArchiveReader(archive) as reader:
        boundary = recorded['source']['boundary'] if recorded is not None else reader.boundary(session_id)
        items = reader.period(session_id, boundary=boundary, stream_id=stream_id, start=start, until=until)
        dossier = build_dossier(items, options['frequency_hz'], options['threshold_dbm'], max_gap_seconds=gap,
                                start=start, until=until, boundary=boundary)
    if recorded is not None:
        _require(same_json(dossier['source'], recorded['source']), OTHER_SOURCE)
        _require(same_json(dossier, recorded['dossier']), 'Записанная карточка не совпадает с пересчитанной')
    return {'source': dossier['source'], 'frequency_hz': dossier['conditions']['frequency_hz'],
            'threshold_dbm': dossier['conditions']['threshold_dbm'], 'max_gap_seconds': gap, 'dossier': dossier}


def export_text(archive, artifact=None, **options) -> str:
    """Return the dossier as text; the last line gives the number of sweeps and the hash of the record."""
    loaded = from_archive(archive, artifact, **options)
    source = loaded['source']
    return (render_dossier(loaded['dossier'])
            + f"Источник: архив сеанса, {plural(source['sweeps'], *SWEEPS)}, SHA-256 записи: "
            f"{source['record_sha256']}.\n")


def export_json(archive, artifact=None, **options) -> bytes:
    """Return the portable dossier artifact, to be checked against the archive by this command again."""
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
               'frequency_hz': args.frequency, 'threshold_dbm': args.threshold, 'max_gap_seconds': args.max_gap}
    if args.artifact is not None:
        _require(all(value is None for value in options.values()), CARRIED)
        artifact = _read_file(args.artifact)
    else:
        missing = [flag for flag, name in NAMED if options[name] is None]
        _require(not missing, 'Для карточки кандидата нужны ' + ', '.join(missing))
        artifact = None
    # The frequency and the threshold are read as the keys of the other commands read them.
    options.update(frequency_hz=None if args.frequency is None else parse_frequency(args.frequency),
                   threshold_dbm=None if args.threshold is None else parse_threshold(args.threshold),
                   max_gap_seconds=None if args.max_gap is None else parse_gap(args.max_gap))
    if args.json:
        return export_json(args.archive, artifact, **options)
    return export_text(args.archive, artifact, **options).encode('utf-8')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Составить карточку кандидата — одной частоты сетки — по архиву сеанса без доступа к прибору')
    parser.add_argument('archive', type=Path, help='архив сеансов SQLite; открывается только для чтения')
    parser.add_argument('artifact', type=Path, nargs='?',
                        help='артефакт карточки кандидата: сверить с архивом и вывести снова')
    parser.add_argument('--list', action='store_true',
                        help='перечислить сеансы и потоки архива с числом свипов и выйти')
    parser.add_argument('--session', metavar='ID', help='сеанс записи')
    parser.add_argument('--stream', metavar='ID',
                        help='поток записи; если в период записан один поток, берётся он')
    parser.add_argument('--from', dest='start', metavar='TIME',
                        help='начало периода, ISO-8601 с зоной; свип относится к периоду по времени начала')
    parser.add_argument('--until', metavar='TIME', help='конец периода, не включая')
    parser.add_argument('--frequency', metavar='HZ',
                        help='частота кандидата в герцах — отсчёт сетки хотя бы одного свипа периода')
    parser.add_argument('--threshold', metavar='DBM',
                        help='порог в dBm: эпизод — свипы подряд, где уровень частоты строго выше него')
    parser.add_argument('--max-gap', metavar='SECONDS',
                        help='промежуток между свипами длиннее этого заканчивает эпизод; без ключа три медианных '
                             'цикла записи')
    parser.add_argument('--output', type=Path, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        if args.list:
            _require(args.artifact is None and args.output is None and not args.json
                     and all(value is None for value in (args.session, args.stream, args.start, args.until,
                                                         args.frequency, args.threshold, args.max_gap)),
                     'С ключом --list другие ключи не задаются')
            with ArchiveReader(args.archive) as reader:
                print(render_listings(reader.listings()), end='')
            return 0
        _require(args.output is not None, 'Нужен --output: файл результата')
        payload = _payload(args)
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.dossier-', delete=False) as target:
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
