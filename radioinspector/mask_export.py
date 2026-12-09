"""Offline period of a session archive against the mask by table of the operator: Russian text or a JSON artifact."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

from .archive_reader import ArchiveReader
from .intercept_export import read_envelope
from .mask_period import build_mask, checked_mask, mask_digest, render_mask
from .occupancy_export import MAX_ARTIFACT_BYTES, readable_refusal
from .period_export import render_listings
from .report_text import SWEEPS, plural
from .spectral_mask import MASK_FORMAT, MAX_MASK_BYTES, parse_spectral_mask
from .sweep_settings import same_json

FORMAT = 'openradioinspector-mask-period'
DAMAGED = 'Некорректный артефакт маски за период'
KEYS = ('mask', 'period', 'source')
MASK_KEYS = ('format', 'format_version', 'name', 'frequency_unit', 'level_unit', 'interpolation', 'vertices')
SOURCE_KEYS = ('boundary', 'from', 'mask_sha256', 'record_sha256', 'session_id', 'stream_id', 'sweeps', 'until')
CARRIED = 'Артефакт маски за период уже содержит сеанс, поток, период и маску, повторно их задавать не нужно'
OTHER_SOURCE = 'Записанный источник не совпадает с архивом: запись периода изменилась либо архив другой'
OTHER_MASK = 'Маска артефакта не соответствует записанному SHA-256 маски'
NEED_MASK = 'Для маски за период нужна --mask'
HEX = frozenset('0123456789abcdef')
NAMED = (('--session', 'session_id'),)
VERTICES = ('вершина', 'вершины', 'вершин')


def _require(condition, message=DAMAGED):
    if not condition:
        raise ValueError(message)


def read_mask(path) -> dict:
    """The mask by table from its file, parsed by the core exactly as a client of the core parses it."""
    with Path(path).open('rb') as source:
        raw = source.read(MAX_MASK_BYTES + 1)
    _require(len(raw) <= MAX_MASK_BYTES, 'Файл маски превышает 65 536 байт')
    try:
        return parse_spectral_mask(raw.decode('utf-8'))
    except UnicodeDecodeError as exc:
        raise ValueError('Файл маски должен быть корректным UTF-8') from exc


def _recorded(raw: bytes) -> dict:
    """The artifact read back: its shape and its mask checked, the period left to the recomputation."""
    artifact = read_envelope(raw, DAMAGED)
    _require(artifact['format'] == FORMAT, 'Нужен артефакт маски за период')
    data = artifact['data']
    _require(type(data) is dict and tuple(sorted(data)) == tuple(sorted(KEYS)), DAMAGED)
    source, mask = data['source'], data['mask']
    _require(type(source) is dict and tuple(sorted(source)) == tuple(sorted(SOURCE_KEYS)), DAMAGED)
    _require(all(isinstance(source[key], str) and source[key].strip() for key in ('session_id', 'stream_id')),
             DAMAGED)
    _require(all(source[key] is None or isinstance(source[key], str) for key in ('from', 'until')), DAMAGED)
    _require(type(source['boundary']) is int and source['boundary'] >= 0, DAMAGED)
    _require(type(source['sweeps']) is int and source['sweeps'] >= 1, DAMAGED)
    for key in ('record_sha256', 'mask_sha256'):
        _require(isinstance(source[key], str) and len(source[key]) == 64 and set(source[key]) <= HEX, DAMAGED)
    _require(type(mask) is dict and tuple(sorted(mask)) == tuple(sorted(MASK_KEYS)) and mask['format'] == MASK_FORMAT,
             DAMAGED)
    try:
        # The mask is read by the core again: anything it refuses makes the artifact damaged, not a bad mask file.
        checked_mask(mask)
    except ValueError as exc:
        raise ValueError(DAMAGED) from exc
    return data


def from_archive(archive, mask=None, artifact=None, **options) -> dict:
    """Return the period against ``mask`` with its source and the mask itself.

    ``mask`` is the mask by table as ``read_mask`` or ``parse_spectral_mask``
    of the core returns it. Without ``artifact`` the period is read from the
    archive with the options of the command. With ``artifact`` the source and
    the mask it recorded are read from the archive again, up to the recorded
    ordinal of arrival of a sweep; the artifact is rejected when the mask it
    carries is not the one whose hash it records, or when the record or the
    recomputed period disagrees with what it carries. The archive is opened
    read-only.
    """
    recorded = None if artifact is None else _recorded(artifact)
    if recorded is not None:
        # The artifact carries its session, period, stream and mask: a second set would be ignored.
        _require(mask is None and not any(value is not None for value in options.values()), CARRIED)
        source = recorded['source']
        mask = recorded['mask']
        options = {'session_id': source['session_id'], 'stream_id': source['stream_id'],
                   'start': source['from'], 'until': source['until']}
    else:
        _require(mask is not None, NEED_MASK)
        # A caller of the library names the keys it needs; those it leaves out are not set.
        options = {'session_id': None, 'stream_id': None, 'start': None, 'until': None,
                   **{key: value for key, value in options.items() if value is not None}}
    checked = checked_mask(mask)
    with ArchiveReader(archive) as reader:
        boundary = recorded['source']['boundary'] if recorded is not None else reader.boundary(options['session_id'])
        period = build_mask(
            reader.period(options['session_id'], boundary=boundary, stream_id=options['stream_id'],
                          start=options['start'], until=options['until']),
            checked, start=options['start'], until=options['until'], boundary=boundary)
    if recorded is not None:
        # The mask travels inside the artifact, so it is checked against the hash recorded next to it.
        _require(mask_digest(checked) == recorded['source']['mask_sha256'], OTHER_MASK)
        _require(same_json(period['source'], recorded['source']), OTHER_SOURCE)
        _require(same_json(period, recorded['period']), 'Записанный период не совпадает с пересчитанным')
    return {'source': period['source'], 'mask': checked, 'period': period}


def export_text(archive, mask=None, artifact=None, **options) -> str:
    """Return the period as text; the last line names the mask and gives its hash and the hash of the record."""
    loaded = from_archive(archive, mask, artifact, **options)
    source, mask = loaded['source'], loaded['mask']
    return (render_mask(loaded['period'], mask)
            + f"Источник: архив сеанса, {plural(source['sweeps'], *SWEEPS)}, маска «{mask['name']}» — "
            f"{plural(len(mask['vertices']), *VERTICES)}, SHA-256 маски: {source['mask_sha256']}, SHA-256 "
            f"записи: {source['record_sha256']}.\n")


def export_json(archive, mask=None, artifact=None, **options) -> bytes:
    """Return the portable artifact of the period, to be checked against the archive by this command again."""
    payload = {'format': FORMAT, 'format_version': 1, 'data': from_archive(archive, mask, artifact, **options)}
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
    """The text or the JSON to write, from the archive and the mask or from the artifact checked against it."""
    options = {'session_id': args.session, 'stream_id': args.stream, 'start': args.start, 'until': args.until}
    if args.artifact is not None:
        _require(args.mask is None and all(value is None for value in options.values()), CARRIED)
        mask, artifact = None, _read_file(args.artifact)
    else:
        needed = ['--mask'] * (args.mask is None) + [flag for flag, name in NAMED if options[name] is None]
        _require(not needed, 'Для маски за период ' + ('нужна ' if len(needed) == 1 else 'нужны ') + ', '.join(needed))
        artifact, mask = None, read_mask(args.mask)
    if args.json:
        return export_json(args.archive, mask, artifact, **options)
    return export_text(args.archive, mask, artifact, **options).encode('utf-8')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Проверить за период архив сеанса по маске — пределам, заданным по частотам, — без доступа '
                    'к прибору')
    parser.add_argument('archive', type=Path, help='архив сеансов SQLite; открывается только для чтения')
    parser.add_argument('artifact', type=Path, nargs='?',
                        help='артефакт маски за период: сверить с архивом и вывести снова')
    parser.add_argument('--mask', type=Path,
                        help='маска по таблице — переносимый артефакт openradioinspector-spectral-mask; без '
                             'артефакта результата обязательна')
    parser.add_argument('--list', action='store_true',
                        help='перечислить сеансы и потоки архива с числом свипов и выйти')
    parser.add_argument('--session', metavar='ID', help='сеанс записи')
    parser.add_argument('--stream', metavar='ID',
                        help='поток записи; без ключа берётся единственный поток, записавший свипы в период')
    parser.add_argument('--from', dest='start', metavar='TIME',
                        help='начало периода, ISO-8601 с зоной; без ключа — с начала записи')
    parser.add_argument('--until', metavar='TIME', help='конец периода, не включая; без ключа — до конца записи')
    parser.add_argument('--output', type=Path, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        if args.list:
            _require(args.artifact is None and args.mask is None and args.output is None and not args.json
                     and all(value is None for value in (args.session, args.stream, args.start, args.until)),
                     'С ключом --list другие ключи не задаются')
            with ArchiveReader(args.archive) as reader:
                print(render_listings(reader.listings()), end='')
            return 0
        _require(args.output is not None, 'Нужен --output: файл результата')
        payload = _payload(args)
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.mask-', delete=False) as target:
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
