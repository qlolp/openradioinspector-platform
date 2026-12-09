"""Offline comparison of two pilots: Russian text or a verified JSON artifact."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

from .intercept_export import envelope, read_envelope
from .pilot_comparison import compare_pilots, render_comparison
from .pilot_export import FORMAT as PILOT_FORMAT, load_pilot
from .occupancy_export import MAX_ARTIFACT_BYTES
from .sweep_settings import same_json

FORMAT = 'openradioinspector-pilot-comparison'
DAMAGED = 'Некорректный артефакт сравнения'


def _require(condition, message=DAMAGED):
    if not condition:
        raise ValueError(message)


def _result(raw: bytes, title: str) -> tuple[dict, dict]:
    """A run as the data of its result artifact, checked the way that artifact is."""
    artifact = read_envelope(raw, f'Некорректный артефакт результата пилота ({title.lower()} файл)')
    _require(artifact['format'] == PILOT_FORMAT, f'{title} файл должен быть артефактом результата пилота')
    return load_pilot(raw), artifact['data']


def _side(data: dict) -> tuple[dict, dict]:
    """A run carried inside a comparison artifact, with the data as recorded."""
    return load_pilot(envelope(data, PILOT_FORMAT)), data


def _read(first_raw: bytes, second_raw) -> dict:
    if second_raw is None:
        artifact = read_envelope(first_raw)
        if artifact['format'] == PILOT_FORMAT:
            raise ValueError('Нужен и второй прогон: два артефакта результата пилота или один артефакт сравнения')
        _require(artifact['format'] == FORMAT)
        _require(set(artifact['data']) == {'first', 'second', 'comparison'})
        # Each run is a result artifact: it is checked the way that artifact is.
        one, one_data = _side(artifact['data']['first'])
        two, two_data = _side(artifact['data']['second'])
        comparison = compare_pilots(one, two)
        _require(same_json(artifact['data']['comparison'], comparison),
                 'Записанное сравнение не совпадает с пересчитанным')
    else:
        one, one_data = _result(first_raw, 'Первый')
        two, two_data = _result(second_raw, 'Второй')
        comparison = compare_pilots(one, two)
    return {'first': one_data, 'second': two_data, 'comparison': comparison}


def _read_file(path: Path) -> bytes:
    with path.open('rb') as source:
        return source.read(MAX_ARTIFACT_BYTES + 1)


def load_comparison(first_raw: bytes, second_raw: bytes = None) -> dict:
    """Return the two runs and their comparison recomputed.

    ``first_raw`` and ``second_raw`` are result artifacts of the pilot: each
    carries its recording, protocol and threshold. A comparison artifact is
    read alone: it takes no second run and is rejected when the recorded
    comparison disagrees with the recomputed one.
    """
    try:
        return _read(first_raw, second_raw)
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        # The refusals of the results arrive in Russian already.
        raise ValueError(DAMAGED) from exc


def export_text(first_raw: bytes, second_raw: bytes = None) -> str:
    """Return the comparison as text; the last line names the two sources and their SHA-256."""
    loaded = load_comparison(first_raw, second_raw)
    if second_raw is None:
        # A comparison artifact: its runs are carried inside, in the canonical form the reader gets.
        second_raw = envelope(loaded['second'], PILOT_FORMAT)
        first_raw = envelope(loaded['first'], PILOT_FORMAT)
    return (render_comparison(loaded['comparison'])
            + f"Источник: первый — {PILOT_FORMAT}, SHA-256 {hashlib.sha256(first_raw).hexdigest()}; "
            f"второй — {PILOT_FORMAT}, SHA-256 {hashlib.sha256(second_raw).hexdigest()}.\n")


def export_json(first_raw: bytes, second_raw: bytes = None) -> bytes:
    """Return the portable comparison artifact of two validated runs."""
    payload = {'format': FORMAT, 'format_version': 1, 'data': load_comparison(first_raw, second_raw)}
    output = (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    # The export is an input of this command again, so it has to pass the input size limit.
    _require(len(output) <= MAX_ARTIFACT_BYTES, 'JSON превышает 2 100 000 байт; сохраните текст или меньшие окна')
    return output


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Поставить рядом два прогона пилота без доступа к прибору')
    parser.add_argument('input', type=Path, help='артефакт результата пилота первого прогона или артефакт сравнения')
    parser.add_argument('second', type=Path, nargs='?', help='артефакт результата пилота второго прогона; '
                        'не нужен для артефакта сравнения')
    parser.add_argument('--output', type=Path, required=True, help='новый файл; существующие файлы не заменяются')
    parser.add_argument('--json', action='store_true', help='сохранить переносимый JSON вместо текста')
    args = parser.parse_args(argv)
    temporary = None
    try:
        first = _read_file(args.input)
        second = None if args.second is None else _read_file(args.second)
        payload = (export_json(first, second) if args.json
                   else export_text(first, second).encode('utf-8'))
        with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix='.compare-', delete=False) as target:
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
