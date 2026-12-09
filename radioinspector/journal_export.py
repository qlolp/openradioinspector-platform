"""Offline journal of a session archive: Russian text or a JSON artifact checked against the archive."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from .archive_reader import ArchiveReader
from .intercept_export import DURATION_TEXT, read_envelope
from .occupancy_export import MAX_ARTIFACT_BYTES, readable_refusal
from .period_export import render_listings
from .report_text import EVENTS, SWEEPS, plural
from .session_journal import build_journal, gap_microseconds, render_journal
from .sweep_settings import same_json

FORMAT = 'openradioinspector-session-journal'
DAMAGED = 'Некорректный артефакт журнала сеанса'
KEYS = ('source', 'max_gap_seconds', 'journal')
SOURCE_KEYS = ('session_id', 'stream_id', 'from', 'until', 'boundary', 'sweeps_boundary', 'sweeps', 'events',
               'record_sha256', 'journal_sha256')
CARRIED = 'Артефакт журнала сеанса уже содержит сеанс, период и порог разрыва, повторно их задавать не нужно'
OTHER_SOURCE = 'Записанный источник не совпадает с архивом: запись периода или журнал изменились либо архив другой'
HEX = frozenset('0123456789abcdef')


def _require(condition, message=DAMAGED):
    if not condition:
        raise ValueError(message)


def _recorded(raw: bytes) -> dict:
    """The artifact read back: its shape and its source checked, the journal left to the recomputation."""
    artifact = read_envelope(raw, DAMAGED)
    _require(artifact['format'] == FORMAT, 'Нужен артефакт журнала сеанса')
    data = artifact['data']
    _require(type(data) is dict and tuple(sorted(data)) == tuple(sorted(KEYS)), DAMAGED)
    source = data['source']
    _require(type(source) is dict and tuple(sorted(source)) == tuple(sorted(SOURCE_KEYS)), DAMAGED)
    _require(all(isinstance(source[key], str) and source[key].strip() for key in ('session_id', 'stream_id')),
             DAMAGED)
    _require(all(source[key] is None or isinstance(source[key], str) for key in ('from', 'until')), DAMAGED)
    _require(all(type(source[key]) is int and source[key] >= 0
                 for key in ('boundary', 'sweeps_boundary', 'sweeps', 'events')), DAMAGED)
    _require(source['sweeps'] >= 1, DAMAGED)
    _require(all(isinstance(source[key], str) and len(source[key]) == 64 and set(source[key]) <= HEX
                 for key in ('record_sha256', 'journal_sha256')), DAMAGED)
    gap = data['max_gap_seconds']
    try:
        _require(gap is None or gap_microseconds(gap) >= 1, DAMAGED)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(DAMAGED) from exc
    return data


def parse_gap(text: str) -> float:
    """The longest interval between two sweeps that is not a break: one plain decimal number of seconds."""
    if not DURATION_TEXT.fullmatch(text):
        raise ValueError('Порог разрыва задаётся одним числом в секундах')
    return float(text)


def from_archive(archive, artifact=None, **options) -> dict:
    """Return the journal with its source and its rule of a break.

    Without ``artifact`` the period is read from the archive with the options
    of the command. With ``artifact`` the source it recorded is read from the
    archive again, up to the recorded sequence of an event and ordinal of
    arrival of a sweep; the artifact is rejected when the record, the journal
    of events or the recomputed journal disagrees with what it carries. The
    archive is opened read-only.
    """
    recorded = None if artifact is None else _recorded(artifact)
    if recorded is not None:
        # The artifact carries its session, period and rule: a second set would be ignored.
        _require(all(value is None for value in options.values()), CARRIED)
        source = recorded['source']
        options = {'session_id': source['session_id'], 'stream_id': source['stream_id'], 'start': source['from'],
                   'until': source['until'], 'max_gap_seconds': recorded['max_gap_seconds']}
    session_id, stream_id = options.get('session_id'), options.get('stream_id')
    start, until, gap = options.get('start'), options.get('until'), options.get('max_gap_seconds')
    with ArchiveReader(archive) as reader:
        carried = recorded['source'] if recorded is not None else None
        boundary = carried['boundary'] if carried is not None else reader.journal_boundary(session_id)
        sweeps_boundary = carried['sweeps_boundary'] if carried is not None else reader.boundary(session_id)
        events = reader.events(session_id, boundary=boundary, start=start, until=until)
        items = reader.period(session_id, boundary=sweeps_boundary, stream_id=stream_id, start=start, until=until)
        journal = build_journal(items, events, max_gap_seconds=gap, start=start, until=until, boundary=boundary,
                                sweeps_boundary=sweeps_boundary)
    if recorded is not None:
        _require(same_json(journal['source'], recorded['source']), OTHER_SOURCE)
        _require(same_json(journal, recorded['journal']), 'Записанный журнал не совпадает с пересчитанным')
    return {'source': journal['source'], 'max_gap_seconds': gap, 'journal': journal}


def export_text(archive, artifact=None, **options) -> str:
    """Return the journal as text; the last line gives the counts and the two hashes."""
    loaded = from_archive(archive, artifact, **options)
    source = loaded['source']
    return (render_journal(loaded['journal'])
            + f"Источник: архив сеанса, {plural(source['sweeps'], *SWEEPS)} и {plural(source['events'], *EVENTS)}, "
            f"SHA-256 записи: {source['record_sha256']}, SHA-256 журнала: {source['journal_sha256']}.\n")


def export_json(archive, artifact=None, **options) -> bytes:
    """Return the portable journal artifact, to be checked against the archive by this command again."""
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
               'max_gap_seconds': args.max_gap}
    if args.artifact is not None:
        _require(all(value is None for value in options.values()), CARRIED)
        artifact = _read_file(args.artifact)
    else:
        _require(args.session is not None, 'Для журнала сеанса нужен --session')
        artifact = None
    options.update(max_gap_seconds=None if args.max_gap is None else parse_gap(args.max_gap))
    if args.json:
        return export_json(args.archive, artifact, **options)
    return export_text(args.archive, artifact, **options).encode('utf-8')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Составить журнал сеанса и оценить непрерывность записи по архиву без доступа к прибору')
    parser.add_argument('archive', type=Path, help='архив сеансов SQLite; открывается только для чтения')
    parser.add_argument('artifact', type=Path, nargs='?', help='артефакт журнала сеанса: сверить с архивом и вывести снова')
    parser.add_argument('--list', action='store_true', help='перечислить сеансы и потоки архива с числом свипов и выйти')
    parser.add_argument('--session', metavar='ID', help='сеанс записи')
    parser.add_argument('--stream', metavar='ID',
                        help='поток записи; если в период записан один поток, берётся он')
    parser.add_argument('--from', dest='start', metavar='TIME',
                        help='начало периода, ISO-8601 с зоной; свип относится к периоду по времени начала')
    parser.add_argument('--until', metavar='TIME', help='конец периода, не включая')
    parser.add_argument('--max-gap', metavar='SECONDS',
                        help='промежуток между свипами длиннее этого — разрыв; без ключа три медианных цикла записи')
    parser.add_argument('--output', type=Path, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        if args.list:
            _require(args.artifact is None and args.output is None and not args.json
                     and all(value is None for value in (args.session, args.stream, args.start, args.until,
                                                         args.max_gap)),
                     'С ключом --list другие ключи не задаются')
            with ArchiveReader(args.archive) as reader:
                print(render_listings(reader.listings()), end='')
            return 0
        _require(args.output is not None, 'Нужен --output: файл результата')
        payload = _payload(args)
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.journal-', delete=False) as target:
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
