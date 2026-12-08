"""Offline conclusion for a period of a session archive: Russian text or a JSON artifact checked against the archive."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from .archive_reader import ArchiveReader
from .conclusion_export import parse_threshold
from .intercept_export import parse_durations, read_envelope
from .observation_conclusion import threshold_value
from .occupancy_export import MAX_ARTIFACT_BYTES, readable_refusal
from .period_conclusion import build_period, render_period
from .report_text import SWEEPS, plural, shown
from .sweep_intercept import validate_intercept_request
from .sweep_settings import same_json

FORMAT = 'openradioinspector-period-conclusion'
DAMAGED = 'Некорректный артефакт заключения за период'
KEYS = ('source', 'threshold_dbm', 'durations_seconds', 'conclusion')
SOURCE_KEYS = ('session_id', 'stream_id', 'from', 'until', 'boundary', 'sweeps', 'record_sha256')
CARRIED = ('Артефакт заключения за период уже содержит сеанс, период, порог и длительности, повторно их задавать '
           'не нужно')
OTHER_SOURCE = 'Записанный источник не совпадает с архивом: запись периода изменилась или архив другой'
HEX = frozenset('0123456789abcdef')
NAMED = (('--session', 'session_id'), ('--threshold', 'threshold_dbm'), ('--durations', 'durations_seconds'))


def _require(condition, message=DAMAGED):
    if not condition:
        raise ValueError(message)


def _recorded(raw: bytes) -> dict:
    """The artifact read back: its shape and its source checked, the conclusion left to the recomputation."""
    artifact = read_envelope(raw, DAMAGED)
    _require(artifact['format'] == FORMAT, 'Нужен артефакт заключения за период')
    data = artifact['data']
    _require(set(data) == set(KEYS), DAMAGED)
    source = data['source']
    _require(isinstance(source, dict) and set(source) == set(SOURCE_KEYS), DAMAGED)
    _require(all(isinstance(source[key], str) and source[key].strip() for key in ('session_id', 'stream_id')), DAMAGED)
    _require(all(source[key] is None or isinstance(source[key], str) for key in ('from', 'until')), DAMAGED)
    _require(type(source['boundary']) is int and source['boundary'] >= 0, DAMAGED)
    _require(type(source['sweeps']) is int and source['sweeps'] >= 1, DAMAGED)
    digest = source['record_sha256']
    _require(isinstance(digest, str) and len(digest) == 64 and set(digest) <= HEX, DAMAGED)
    try:
        _require(threshold_value(data['threshold_dbm']) is not None, DAMAGED)
        validate_intercept_request({'sweep_id': 'durations', 'before': 0, 'after': 0,
                                    'durations_seconds': data['durations_seconds']})
    except (ValueError, TypeError) as exc:
        raise ValueError(DAMAGED) from exc
    return data


def from_archive(archive, artifact=None, **options) -> dict:
    """Return the period conclusion with its source, threshold and durations.

    Without ``artifact`` the period is read from the archive with the options
    of the command. With ``artifact`` the source it recorded is read from the
    archive again, up to the recorded ordinal of arrival; the artifact is
    rejected when the record or the recomputed conclusion disagrees with what
    it carries. The archive is opened read-only.
    """
    recorded = None if artifact is None else _recorded(artifact)
    if recorded is not None:
        # The artifact carries its session, period, threshold and durations: a second set would be ignored.
        _require(all(value is None for value in options.values()), CARRIED)
        options = dict(zip(('session_id', 'stream_id', 'start', 'until'), (
            recorded['source'][key] for key in ('session_id', 'stream_id', 'from', 'until'))),
            threshold_dbm=recorded['threshold_dbm'], durations_seconds=recorded['durations_seconds'])
    with ArchiveReader(archive) as reader:
        session_id, stream_id = options.get('session_id'), options.get('stream_id')
        start, until = options.get('start'), options.get('until')
        boundary = recorded['source']['boundary'] if recorded is not None else reader.boundary(session_id)
        items = reader.period(session_id, boundary=boundary, stream_id=stream_id, start=start, until=until)
        conclusion = build_period(items, options['threshold_dbm'], options['durations_seconds'],
                                  start=start, until=until, boundary=boundary)
    if recorded is not None:
        _require(same_json(conclusion['source'], recorded['source']), OTHER_SOURCE)
        _require(same_json(conclusion, recorded['conclusion']), 'Записанное заключение не совпадает с пересчитанным')
    return {'source': conclusion['source'], 'threshold_dbm': conclusion['registered']['threshold_dbm'],
            'durations_seconds': conclusion['durations_seconds'], 'conclusion': conclusion}


def render_listings(rows) -> str:
    """Sessions and streams of an archive with the sweeps each recorded; a session heads its lines."""
    if not rows:
        return 'В архиве нет записанных свипов\n'
    sessions: dict = {}
    for session_id, stream_id, count in rows:
        sessions.setdefault(session_id, []).append((stream_id, count))
    lines = []
    for session_id, streams in sessions.items():
        total = sum(count for _, count in streams)
        lines.append(f"Сеанс {shown(session_id)}: {plural(len(streams), 'поток', 'потока', 'потоков')}, "
                     f"{plural(total, *SWEEPS)}")
        lines.extend(f"  поток {shown(stream_id)}: {plural(count, *SWEEPS)}" for stream_id, count in streams)
    return '\n'.join(lines) + '\n'


def export_text(archive, artifact=None, **options) -> str:
    """Return the conclusion as text; the last line gives the number of sweeps and the hash of the record."""
    loaded = from_archive(archive, artifact, **options)
    return (render_period(loaded['conclusion'])
            + f"Источник: архив сеанса, {plural(loaded['source']['sweeps'], *SWEEPS)}, SHA-256 записи: "
            f"{loaded['source']['record_sha256']}.\n")


def export_json(archive, artifact=None, **options) -> bytes:
    """Return the portable period artifact, to be checked against the archive by this command again."""
    payload = {'format': FORMAT, 'format_version': 1, 'data': from_archive(archive, artifact, **options)}
    output = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    # The export is an input of this command again, so it has to pass the input size limit.
    _require(len(output) <= MAX_ARTIFACT_BYTES, 'JSON превышает 2 100 000 байт; сохраните текст или уменьшите период')
    return output


def _read_file(path: Path) -> bytes:
    with path.open('rb') as source:
        raw = source.read(MAX_ARTIFACT_BYTES + 1)
    _require(len(raw) <= MAX_ARTIFACT_BYTES, 'Файл превышает 2 100 000 байт')
    return raw


def _payload(args) -> bytes:
    """The text or the JSON to write, from the archive alone or from the artifact checked against it."""
    options = {'session_id': args.session, 'stream_id': args.stream, 'start': args.start, 'until': args.until,
               'threshold_dbm': args.threshold, 'durations_seconds': args.durations}
    if args.artifact is not None:
        _require(all(value is None for value in options.values()), CARRIED)
        artifact = _read_file(args.artifact)
    else:
        missing = [flag for flag, name in NAMED if options[name] is None]
        _require(not missing, 'Для заключения за период нужны ' + ', '.join(missing))
        artifact = None
    options.update(threshold_dbm=None if args.threshold is None else parse_threshold(args.threshold),
                   durations_seconds=None if args.durations is None else parse_durations(args.durations))
    if args.json:
        return export_json(args.archive, artifact, **options)
    return export_text(args.archive, artifact, **options).encode('utf-8')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Составить заключение за период по архиву сеанса без доступа к прибору')
    parser.add_argument('archive', type=Path, help='архив сеансов SQLite; открывается только для чтения')
    parser.add_argument('artifact', type=Path, nargs='?',
                        help='артефакт заключения за период: сверить с архивом и вывести снова')
    parser.add_argument('--list', action='store_true',
                        help='перечислить сеансы и потоки архива с числом свипов и выйти')
    parser.add_argument('--session', metavar='ID', help='сеанс записи')
    parser.add_argument('--stream', metavar='ID',
                        help='поток записи; если в период записан один поток, берётся он')
    parser.add_argument('--from', dest='start', metavar='TIME',
                        help='начало периода, ISO-8601 с зоной; свип относится к периоду по времени начала')
    parser.add_argument('--until', metavar='TIME', help='конец периода, не включая')
    parser.add_argument('--threshold', metavar='DBM', help='порог в dBm: регистрируется уровень строго выше него')
    parser.add_argument('--durations',
                        help='длительности передачи в секундах через запятую, 1–16 различных значений')
    parser.add_argument('--output', type=Path, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        if args.list:
            _require(args.artifact is None and args.output is None and not args.json
                     and all(value is None for value in (args.session, args.stream, args.start, args.until,
                                                         args.threshold, args.durations)),
                     'С ключом --list другие ключи не задаются')
            with ArchiveReader(args.archive) as reader:
                print(render_listings(reader.listings()), end='')
            return 0
        _require(args.output is not None, 'Нужен --output: файл результата')
        payload = _payload(args)
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.period-', delete=False) as target:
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
