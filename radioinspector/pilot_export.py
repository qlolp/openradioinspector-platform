"""Offline pilot metrics: a recorded sweep window, a protocol of controlled transmissions, a report."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

from .conclusion_export import parse_threshold
from .intercept_export import (
    FORMAT as INTERCEPT_FORMAT, OCCUPANCY_FORMAT, envelope, load_window, parse_durations, read_envelope,
    rebuilt_window,
)
from .observation_conclusion import threshold_value
from .pilot_metrics import protocol_durations, render_pilot, score_pilot, validate_protocol
from .occupancy_export import MAX_ARTIFACT_BYTES
from .sweep_settings import same_json

FORMAT = 'openradioinspector-pilot-result'
PROTOCOL_FORMAT = 'openradioinspector-pilot-protocol'


def _require(condition, message='Некорректный или несогласованный артефакт результата'):
    if not condition:
        raise ValueError(message)


def load_protocol(raw: bytes) -> dict:
    """Return the data of a protocol artifact, validated as a protocol.

    Whether the recording sees the objects of the protocol at all is checked
    against the recording, by the scoring.
    """
    try:
        artifact = read_envelope(raw, 'Некорректный артефакт протокола')
        _require(artifact['format'] == PROTOCOL_FORMAT, 'Нужен артефакт протокола контрольных передач')
        validate_protocol(artifact['data'])
        return artifact['data']
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError('Некорректный артефакт протокола') from exc


def _read(raw: bytes, protocol_raw, durations_seconds, threshold_dbm) -> dict:
    artifact = read_envelope(raw)
    data = artifact['data']
    source = artifact['format']
    if source == FORMAT:
        # The result carries its own protocol, durations and threshold: a second set would be ignored.
        _require(protocol_raw is None and durations_seconds is None and threshold_dbm is None,
                 'Артефакт результата уже содержит протокол, длительности и порог, повторно их задавать не нужно')
        _require(set(data) == {'window', 'threshold_dbm', 'protocol', 'result'})
        # The window and the protocol are checked the way the artifacts they are.
        window = load_window(envelope(data['window'], INTERCEPT_FORMAT))
        protocol = load_protocol(envelope(data['protocol'], PROTOCOL_FORMAT))
        threshold = threshold_value(data['threshold_dbm'])
        result = score_pilot(window, protocol, threshold)
        _require(same_json(data['result'], result), 'Записанный результат не совпадает с пересчитанным')
    elif source in (OCCUPANCY_FORMAT, INTERCEPT_FORMAT):
        _require(protocol_raw is not None, 'Для метрик пилота нужен протокол контрольных передач (--protocol)')
        if source == OCCUPANCY_FORMAT:
            _require(threshold_dbm is None, 'Выгрузка занятости уже содержит порог, повторно его задавать не нужно')
            protocol = load_protocol(protocol_raw)
            # An occupancy export carries no durations: the objects of the protocol are the natural ones.
            if durations_seconds is None:
                durations_seconds = protocol_durations(protocol)
            window = rebuilt_window(load_window(raw, durations_seconds))
            threshold = threshold_value(data['occupancy']['threshold_dbm'])
        else:
            window = load_window(raw, durations_seconds)
            protocol = load_protocol(protocol_raw)
            threshold = threshold_value(threshold_dbm)
        result = score_pilot(window, protocol, threshold)
    else:
        raise ValueError('Нужна запись: выгрузка занятости, артефакт границ перехвата или артефакт результата')
    return {'window': window, 'protocol': protocol, 'threshold_dbm': threshold, 'result': result, 'source': source}


def _read_file(path: Path) -> bytes:
    with path.open('rb') as source:
        return source.read(MAX_ARTIFACT_BYTES + 1)


def _checked(raw: bytes, protocol_raw, durations_seconds, threshold_dbm) -> dict:
    try:
        return _read(raw, protocol_raw, durations_seconds, threshold_dbm)
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        # The refusals of the window and of the protocol arrive in Russian already.
        raise ValueError('Некорректный артефакт результата') from exc


def load_pilot(raw: bytes, protocol_raw: bytes = None, durations_seconds=None, threshold_dbm=None) -> dict:
    """Return the validated window with the protocol, the threshold and the metrics recomputed.

    The recording is an occupancy export (its recorded threshold; without
    ``durations_seconds`` the durations of the protocol's objects are taken) or
    an intercept artifact (its durations, the ``threshold_dbm``). Both need the
    protocol artifact ``protocol_raw``. A result artifact carries everything,
    takes no options and is rejected when the recorded result disagrees with the
    recomputed one.
    """
    loaded = _checked(raw, protocol_raw, durations_seconds, threshold_dbm)
    return dict(loaded['window'], protocol=loaded['protocol'], threshold_dbm=loaded['threshold_dbm'],
                result=loaded['result'])


def export_text(raw: bytes, protocol_raw: bytes = None, durations_seconds=None, threshold_dbm=None) -> str:
    """Return the metrics as text; the last line names the source and the hashes of the inputs."""
    loaded = _checked(raw, protocol_raw, durations_seconds, threshold_dbm)
    if protocol_raw is None:
        # A result artifact: its protocol is carried inside, in the canonical form the reader gets.
        protocol_raw = envelope(loaded['protocol'], PROTOCOL_FORMAT)
    recording = hashlib.sha256(raw).hexdigest()
    protocol = hashlib.sha256(protocol_raw).hexdigest()
    return (render_pilot(loaded['result'])
            + f"Источник: {loaded['source']}, SHA-256 {recording}; протокол: SHA-256 {protocol}.\n")


def export_json(raw: bytes, protocol_raw: bytes = None, durations_seconds=None, threshold_dbm=None) -> bytes:
    """Return the portable result artifact of a validated recording and protocol."""
    loaded = _checked(raw, protocol_raw, durations_seconds, threshold_dbm)
    payload = {
        'format': FORMAT, 'format_version': 1,
        'data': {'window': loaded['window'], 'threshold_dbm': loaded['threshold_dbm'],
                 'protocol': loaded['protocol'], 'result': loaded['result']},
    }
    output = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    # The export is an input of this command again, so it has to pass the input size limit.
    _require(len(output) <= MAX_ARTIFACT_BYTES, 'JSON превышает 2 100 000 байт; сохраните текст или меньшее окно')
    return output


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Оценить пилот по контрольным передачам без доступа к прибору')
    parser.add_argument('input', type=Path, help='запись: выгрузка занятости, артефакт границ перехвата или '
                        'артефакт результата пилота')
    parser.add_argument('--protocol', type=Path, help='артефакт протокола контрольных передач; '
                        'не нужен для артефакта результата')
    parser.add_argument('--output', type=Path, required=True, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--durations', help='длительности передачи в секундах через запятую, 1–16 различных значений; '
                        'для выгрузки занятости по умолчанию берутся длительности передач протокола')
    parser.add_argument('--threshold', metavar='DBM', help='порог в dBm для артефакта границ перехвата; выгрузка '
                        'занятости содержит свой порог')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        durations = None if args.durations is None else parse_durations(args.durations)
        threshold = None if args.threshold is None else parse_threshold(args.threshold)
        raw = _read_file(args.input)
        protocol = None if args.protocol is None else _read_file(args.protocol)
        payload = (export_json(raw, protocol, durations, threshold) if args.json
                   else export_text(raw, protocol, durations, threshold).encode('utf-8'))
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.pilot-', delete=False) as target:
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
