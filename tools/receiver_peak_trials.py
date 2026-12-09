"""Repeat a peak on three fixed antennas with one changed receiver setting per trial."""
import argparse
import json
from pathlib import Path
import time
from types import SimpleNamespace

from tools.receiver_grid import Node, acquire, cancellation, run_lock, save, windows
from tools.receiver_grid_compare import compare
from tools.receiver_grid_restore import guarded


def variants(hz):
    low, high = next((lo, hi) for lo, hi in windows() if lo <= hz <= hi)
    shift = 100_000 if hz - low >= 100_000 else -100_000
    return [('repeat-1', low, high, 10_000), ('repeat-2', low, high, 10_000),
            ('repeat-3', low, high, 10_000), ('shift', low+shift, high+shift, 10_000),
            ('rbw', low, high, 30_000)]


def run(args):
    node = Node(args.node)
    ports = [args.tiny_port, args.rf_port, args.ar_port]
    for hz in (32_170_000, 102_000_000, 164_630_000):
        root = args.output / str(hz)
        root.mkdir(mode=0o700)
        for name, lo, hi, rbw in variants(hz):
            folder = root / name
            folder.mkdir(mode=0o700)
            with run_lock(folder), guarded(node, ports[1], folder) as usb:
                acquire(SimpleNamespace(output=folder, start_hz=lo, stop_hz=hi, rbw_hz=rbw, rf_identity=usb,
                        receive_path='separate-antennas', timeout=90, resume=False), node, [(lo, hi)], ports)
            if name != 'repeat-1':
                save(root / (name + '.json'), compare(root / 'repeat-1', folder, hz, name == 'shift'))
        # Use the same endpoint as both desktop clients. AOR's measurement of the
        # selected bin provides a cursor independent of when the archive was reopened.
        folder = root / 'repeat-1' / '0001'
        sid = json.loads((folder / 'session.json').read_bytes())['id']
        with (folder / 'originals.ndjson').open() as originals:
            at = next(row['measurement']['interval']['ended_at'] for line in originals if
                      (row := json.loads(line)).get('kind') == 'observation' and row['measurement']['frequency_hz'] == hz)
        path = '/sessions/' + sid + '/peak-checks'
        result = node.request(path, dict(frequency_hz=hz, at=at))
        deadline = time.monotonic() + 240
        while result['state'] == 'running' and time.monotonic() < deadline:
            time.sleep(.8)
            result = node.request(path + '/' + result['id'])
            save(root / 'check.json', result)
        if result['state'] != 'complete' or not all(result.get(k) for k in ('rf_restored','wide_restored','receiver_restored')):
            raise RuntimeError(f'{hz}: inspect the local check.json before continuing')
        print(hz, 'five captures and verified return', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('node', 'tiny-port', 'rf-port', 'ar-port'):
        parser.add_argument('--' + option, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(mode=0o700, parents=True)
    with run_lock(args.output), cancellation():
        run(args)
