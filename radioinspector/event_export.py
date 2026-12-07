"""Offline export of the threshold events of a recorded sweep window: CSV or a verified JSON artifact."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile

from .conclusion_export import parse_threshold
from .contracts import parse_time
from .intercept_export import (
    FORMAT as INTERCEPT_FORMAT, OCCUPANCY_FORMAT, envelope, load_window, parse_durations, read_envelope,
    rebuilt_window,
)
from .observation_conclusion import threshold_value
from .pilot_export import PROTOCOL_FORMAT, load_pilot, load_protocol
from .pilot_metrics import list_events
from .occupancy_export import MAX_ARTIFACT_BYTES
from .sweep_settings import same_json

FORMAT = 'openradioinspector-threshold-events'
MAX_CSV_BYTES = 16 * 1024 * 1024
DAMAGED = 'Некорректный артефакт событий'
COLUMNS = ('format_version', 'artifact_sha256', 'session_id_json', 'stream_id_json', 'anchor_id_json',
           'started_at_utc', 'ended_at_utc', 'threshold_dbm', 'sweep_id_json', 'sweep_offset',
           'sweep_started_at_utc', 'sweep_ended_at_utc', 'bin_index', 'frequency_hz', 'level_dbm',
           'explained_by_json', 'control_of_json')


class _CSVBuffer(io.StringIO):
    """Bound the rows: a dense window gives many events."""
    def __init__(self):
        super().__init__(newline='')
        self.byte_count = 0

    def write(self, text):
        self.byte_count += len(text.encode('utf-8'))
        if self.byte_count > MAX_CSV_BYTES:
            raise ValueError('CSV превышает 16 MiB; экспортируйте меньшее окно')
        return super().write(text)


def _require(condition, message=DAMAGED):
    if not condition:
        raise ValueError(message)


def _read(raw: bytes, protocol_raw, durations_seconds, threshold_dbm) -> dict:
    artifact = read_envelope(raw, DAMAGED)
    data = artifact['data']
    source = artifact['format']
    if source == FORMAT:
        # The events carry their own protocol, durations and threshold: a second set would be ignored.
        _require(protocol_raw is None and durations_seconds is None and threshold_dbm is None,
                 'Артефакт событий уже содержит протокол, длительности и порог, повторно их задавать не нужно')
        _require(set(data) == {'window', 'threshold_dbm', 'protocol', 'events', 'summary'})
        # The window and the protocol are checked the way the artifacts they are.
        window = load_window(envelope(data['window'], INTERCEPT_FORMAT))
        protocol = None if data['protocol'] is None else load_protocol(envelope(data['protocol'], PROTOCOL_FORMAT))
        threshold = threshold_value(data['threshold_dbm'])
        events = list_events(window, protocol, threshold)
        _require(same_json(data['events'], events['events']) and same_json(data['summary'], events['summary']),
                 'Записанные события не совпадают с пересчитанными')
    elif protocol_raw is None and source in (OCCUPANCY_FORMAT, INTERCEPT_FORMAT):
        # Without a protocol nothing explains the events; the durations still shape the window.
        if source == OCCUPANCY_FORMAT:
            _require(threshold_dbm is None, 'Выгрузка занятости уже содержит порог, повторно его задавать не нужно')
            window = rebuilt_window(load_window(raw, durations_seconds))
            threshold = threshold_value(data['occupancy']['threshold_dbm'])
        else:
            window = load_window(raw, durations_seconds)
            threshold = threshold_value(threshold_dbm)
        protocol = None
        events = list_events(window, None, threshold)
    else:
        # With a protocol the recording is read as the pilot reads it, a pilot result artifact included.
        if source == INTERCEPT_FORMAT:
            _require(threshold_dbm is not None, 'Для событий по порогу нужен порог dBm')
        loaded = load_pilot(raw, protocol_raw, durations_seconds, threshold_dbm)
        protocol, threshold = loaded['protocol'], loaded['threshold_dbm']
        # The window comes back spread over the dictionary of the pilot, ahead of its protocol and result.
        window = {key: value for key, value in loaded.items() if key not in ('protocol', 'threshold_dbm', 'result')}
        events = list_events(window, protocol, threshold)
    return {'window': window, 'protocol': protocol, 'threshold_dbm': threshold, **events, 'source': source}


def _read_file(path: Path) -> bytes:
    with path.open('rb') as source:
        return source.read(MAX_ARTIFACT_BYTES + 1)


def _checked(raw: bytes, protocol_raw, durations_seconds, threshold_dbm) -> dict:
    try:
        return _read(raw, protocol_raw, durations_seconds, threshold_dbm)
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        # The refusals of the window and of the protocol arrive in Russian already.
        raise ValueError(DAMAGED) from exc


def load_events(raw: bytes, protocol_raw: bytes = None, durations_seconds=None, threshold_dbm=None) -> dict:
    """Return the validated window with its threshold, the protocol and the events recomputed.

    The recording is an occupancy export (its recorded threshold), an intercept
    artifact (its durations, the ``threshold_dbm``), a pilot result artifact or
    an events artifact. The first two need ``durations_seconds`` or a protocol
    whose objects give them; ``protocol_raw`` is optional everywhere but inside
    the pilot result and the events artifact, which carry their own. An events
    artifact takes no options and is rejected when the recorded events disagree
    with the recomputed ones.
    """
    loaded = _checked(raw, protocol_raw, durations_seconds, threshold_dbm)
    return {key: loaded[key] for key in ('window', 'protocol', 'threshold_dbm', 'events', 'summary')}


def export_csv(raw: bytes, protocol_raw: bytes = None, durations_seconds=None, threshold_dbm=None) -> str:
    """Return one row per event; a row without a protocol says ``unknown`` where the protocol would explain."""
    loaded = _checked(raw, protocol_raw, durations_seconds, threshold_dbm)
    window, events = loaded['window'], loaded['events']
    with_protocol = loaded['protocol'] is not None
    out = _CSVBuffer()
    writer = csv.writer(out, lineterminator='\r\n')
    # IDs are JSON strings/arrays, so spreadsheet cells never begin with a formula.
    writer.writerow(COLUMNS)
    encoded = lambda value: json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    prefix = [1, hashlib.sha256(raw).hexdigest(),
              *(encoded(window[key]) for key in ('session_id', 'stream_id', 'anchor_id')),
              min((item['interval']['started_at'] for item in window['items']), key=parse_time),
              max((item['interval']['ended_at'] for item in window['items']), key=parse_time),
              loaded['threshold_dbm']]
    for event in events:
        names = [encoded(event[key]) for key in ('explained_by', 'control_of')] if with_protocol else ['unknown'] * 2
        writer.writerow(prefix + [encoded(event['sweep_id']), event['offset'], event['interval']['started_at'],
                                  event['interval']['ended_at'], event['bin_index'], event['frequency_hz'],
                                  event['level_dbm'], *names])
    return out.getvalue()


def export_json(raw: bytes, protocol_raw: bytes = None, durations_seconds=None, threshold_dbm=None) -> bytes:
    """Return the portable events artifact of a validated recording."""
    loaded = _checked(raw, protocol_raw, durations_seconds, threshold_dbm)
    payload = {
        'format': FORMAT, 'format_version': 1,
        'data': {'window': loaded['window'], 'threshold_dbm': loaded['threshold_dbm'], 'protocol': loaded['protocol'],
                 'events': loaded['events'], 'summary': loaded['summary']},
    }
    output = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    # The export is an input of this command again, so it has to pass the input size limit.
    _require(len(output) <= MAX_ARTIFACT_BYTES, 'JSON превышает 2 100 000 байт; экспортируйте CSV или меньшее окно')
    return output


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Выгрузить события по порогу из записи свипов без доступа к прибору')
    parser.add_argument('input', type=Path, help='запись: выгрузка занятости, артефакт границ перехвата, '
                        'артефакт результата пилота или артефакт событий')
    parser.add_argument('--protocol', type=Path, help='артефакт протокола контрольных передач: события получают '
                        'объяснение; не нужен для артефакта результата и артефакта событий')
    parser.add_argument('--output', type=Path, required=True, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--durations', help='длительности передачи в секундах через запятую, 1–16 различных значений; '
                        'нужны для выгрузки занятости, с протоколом берутся из него')
    parser.add_argument('--threshold', metavar='DBM', help='порог в dBm для артефакта границ перехвата; выгрузка '
                        'занятости содержит свой порог')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо CSV')
    args = parser.parse_args(argv)
    temporary = None
    try:
        durations = None if args.durations is None else parse_durations(args.durations)
        threshold = None if args.threshold is None else parse_threshold(args.threshold)
        raw = _read_file(args.input)
        protocol = None if args.protocol is None else _read_file(args.protocol)
        payload = (export_json(raw, protocol, durations, threshold) if args.json
                   else export_csv(raw, protocol, durations, threshold).encode('utf-8'))
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.events-', delete=False) as target:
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
