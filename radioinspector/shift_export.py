"""Offline conclusion over several exported windows of one session: Russian text or a verified JSON artifact."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

from .conclusion_export import FORMAT as CONCLUSION_FORMAT, load_conclusion, parse_threshold
from .intercept_export import (
    FORMAT as INTERCEPT_FORMAT, OCCUPANCY_FORMAT, envelope, load_window, parse_durations, read_envelope,
    rebuilt_window,
)
from .observation_conclusion import threshold_value
from .occupancy_export import MAX_ARTIFACT_BYTES
from .report_text import plural
from .shift_conclusion import MAX_WINDOWS, WINDOWS, build_shift, render_shift
from .sweep_settings import same_json

FORMAT = 'openradioinspector-shift-conclusion'
DAMAGED = 'Некорректный артефакт заключения за смену'
KEYS = ('windows', 'threshold_dbm', 'durations_seconds', 'conclusion')


def _require(condition, message=DAMAGED):
    if not condition:
        raise ValueError(message)


def _window(raw: bytes, threshold_dbm, durations_seconds) -> dict:
    """One window with the threshold it was read with; the threshold is ``None`` where none was given."""
    artifact = read_envelope(raw)
    source = artifact['format']
    if source == OCCUPANCY_FORMAT:
        recorded = threshold_value(artifact['data']['occupancy']['threshold_dbm'])
        if threshold_dbm is not None and threshold_value(threshold_dbm) != recorded:
            raise ValueError('Порог выгрузки занятости отличается от заданного ключом --threshold')
        return {'window': rebuilt_window(load_window(raw, durations_seconds)), 'threshold_dbm': recorded}
    if source == INTERCEPT_FORMAT:
        return {'window': load_window(raw, None), 'threshold_dbm': threshold_value(threshold_dbm)}
    if source == CONCLUSION_FORMAT:
        loaded = load_conclusion(raw)
        recorded = loaded['threshold_dbm']
        if recorded is not None and threshold_dbm is not None and threshold_value(threshold_dbm) != recorded:
            raise ValueError('Порог артефакта заключения отличается от заданного ключом --threshold')
        return {'window': {key: value for key, value in loaded.items() if key not in ('threshold_dbm', 'conclusion')},
                'threshold_dbm': threshold_value(threshold_dbm) if recorded is None else recorded}
    raise ValueError('Нужны окна: выгрузка занятости, артефакт границ перехвата или артефакт заключения')


def _artifact(raw: bytes) -> dict:
    """The shift artifact read back: every window is checked the way an intercept artifact is."""
    data = read_envelope(raw, DAMAGED)['data']
    _require(set(data) == set(KEYS))
    _require(isinstance(data['windows'], list) and 1 <= len(data['windows']) <= MAX_WINDOWS)
    windows = [load_window(envelope(window, INTERCEPT_FORMAT)) for window in data['windows']]
    conclusion = build_shift(windows, [data['threshold_dbm']] * len(windows), data['durations_seconds'])
    _require(same_json(data['conclusion'], conclusion), 'Записанное заключение не совпадает с пересчитанным')
    return dict(data, conclusion=conclusion)


def _read(raws: list, threshold_dbm, durations_seconds) -> dict:
    if len(raws) == 1 and read_envelope(raws[0])['format'] == FORMAT:
        # The shift carries its own windows, threshold and durations: a second set would be ignored.
        _require(threshold_dbm is None and durations_seconds is None,
                 'Артефакт заключения за смену уже содержит порог и длительности, повторно их задавать не нужно')
        return _artifact(raws[0])
    entries = [_window(raw, threshold_dbm, durations_seconds) for raw in raws]
    windows = [entry['window'] for entry in entries]
    # Without durations of its own the shift takes the distinct durations its windows carry.
    carried = durations_seconds if durations_seconds is not None else \
        sorted({value for window in windows for value in window['durations_seconds']})
    conclusion = build_shift(windows, [entry['threshold_dbm'] for entry in entries], carried)
    return {'windows': windows, 'threshold_dbm': conclusion['registered']['threshold_dbm'],
            'durations_seconds': conclusion['durations_seconds'], 'conclusion': conclusion}


def _read_file(path: Path) -> bytes:
    with path.open('rb') as source:
        return source.read(MAX_ARTIFACT_BYTES + 1)


def _checked(raws: list, threshold_dbm, durations_seconds) -> dict:
    if not 1 <= len(raws) <= MAX_WINDOWS:
        raise ValueError(f'Для заключения за смену нужно от 1 до {MAX_WINDOWS} окон')
    try:
        return _read(raws, threshold_dbm, durations_seconds)
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        # The refusals of the windows arrive in Russian already.
        raise ValueError(DAMAGED) from exc


def load_shift(raws: list, threshold_dbm=None, durations_seconds=None) -> dict:
    """Return the windows of a shift with its threshold and durations, and the conclusion recomputed.

    ``raws`` are exports of one session: an occupancy export needs
    ``durations_seconds``, an intercept artifact the ``threshold_dbm``, and an
    artifact of a window's conclusion carries both. A shift artifact is read
    alone: it takes no options and is rejected when the recorded conclusion
    disagrees with the recomputed one.
    """
    return _checked(raws, threshold_dbm, durations_seconds)


def export_text(raws: list, threshold_dbm=None, durations_seconds=None) -> str:
    """Return the conclusion as text; the last line gives the number of windows and the hash of their list.

    The hash of the list is the SHA-256 of the SHA-256 digests of the windows
    joined in the order given. From a shift artifact the windows are taken as
    the artifact carries them.
    """
    loaded = _checked(raws, threshold_dbm, durations_seconds)
    if len(raws) == 1 and read_envelope(raws[0])['format'] == FORMAT:
        raws = [envelope(window, INTERCEPT_FORMAT) for window in loaded['windows']]
    digests = ''.join(hashlib.sha256(raw).hexdigest() for raw in raws)
    return (render_shift(loaded['conclusion'])
            + f"Источник: {plural(loaded['conclusion']['conditions']['windows'], *WINDOWS)}, SHA-256 списка: "
            f"{hashlib.sha256(digests.encode('ascii')).hexdigest()}.\n")


def export_json(raws: list, threshold_dbm=None, durations_seconds=None) -> bytes:
    """Return the portable shift artifact of validated windows."""
    payload = {'format': FORMAT, 'format_version': 1, 'data': _checked(raws, threshold_dbm, durations_seconds)}
    output = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    # The export is an input of this command again, so it has to pass the input size limit.
    _require(len(output) <= MAX_ARTIFACT_BYTES, 'JSON превышает 2 100 000 байт; сохраните текст или возьмите меньше окон')
    return output


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Составить заключение за смену по нескольким окнам свипов без доступа к прибору')
    parser.add_argument('inputs', type=Path, nargs='+', help='окна одного сеанса: выгрузки занятости, артефакты '
                        'границ перехвата или артефакты заключения; или один артефакт заключения за смену')
    parser.add_argument('--output', type=Path, required=True, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--durations', help='длительности передачи в секундах через запятую, 1–16 различных '
                        'значений; нужны для выгрузки занятости, иначе берутся длительности, которые несут окна')
    parser.add_argument('--threshold', metavar='DBM', help='порог в dBm для артефактов границ перехвата; '
                        'выгрузка занятости и артефакт заключения содержат свой порог')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        if len(args.inputs) > MAX_WINDOWS:
            raise ValueError(f'Для заключения за смену нужно от 1 до {MAX_WINDOWS} окон')
        durations = None if args.durations is None else parse_durations(args.durations)
        threshold = None if args.threshold is None else parse_threshold(args.threshold)
        raws = [_read_file(path) for path in args.inputs]
        payload = (export_json(raws, threshold, durations) if args.json
                   else export_text(raws, threshold, durations).encode('utf-8'))
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.shift-', delete=False) as target:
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
