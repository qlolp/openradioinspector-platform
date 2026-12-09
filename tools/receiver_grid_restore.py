"""Save and restore a hardware-identified RF Explorer profile through the native core."""
from contextlib import contextmanager
import json
import time
from uuid import uuid4

from tools.receiver_grid import save


def read_profile(node, port, saved=None):
    sid = 'rf-profile-' + uuid4().hex
    stream = sid + '-rf'
    settings = dict(adapter='rf-explorer-3g-serial', baud=500000, period_s=0.1)
    if saved is not None:
        settings['restore_profile'] = saved
    path = '/sessions/' + sid
    node.request('/sessions', dict(id=sid, name='RF Explorer · профиль приёма',
                 metadata=dict(receive_only=True), streams=[dict(id=stream, device='RF Explorer 3G Combo',
                 role='spectrum_analyzer', port=port, level_unit='dBm', settings=settings)]))
    node.request(path + '/start', {})
    try:
        node.request(path + '/streams/' + stream + '/start', {})
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            rows = node.request(path + '/sweeps?stream_id=' + stream + '&limit=1')
            if rows:
                row = rows[0]
                if row['session_id'] != sid or row['stream_id'] != stream:
                    raise ValueError('Unexpected RF Explorer original')
                data = row['settings']
                if (data.get('adapter') != 'rf-explorer-3g-serial' or data.get('settings_readback') is not True
                        or data.get('simulated') is not False or not data.get('usb_identity')
                        or not data.get('configuration_readback')):
                    raise ValueError('The core did not identify the USB connector and return a physical C0 readback')
                if data.get('detector') not in ('normal', 'max_hold'):
                    raise ValueError('Unsupported original RF Explorer detector: ' + str(data.get('detector')))
                return dict(session_id=sid, source_id=row['id'], interval=row['interval'],
                            profile={k: data[k] for k in ('configuration_readback', 'usb_identity')})
            failures = [w['last_error'] for w in node.request(path + '/workers') if w.get('last_error')]
            if failures:
                raise RuntimeError('; '.join(failures))
            time.sleep(.15)
        raise TimeoutError('Fresh RF Explorer C0 and original sweep required')
    finally:
        node.request(path + '/stop', {})


def restore(node, port, path):
    entry = json.loads(path.read_bytes())
    if entry['port'] != port:
        raise ValueError('RF Explorer restore port differs from saved port')
    try:
        current = read_profile(node, port, entry['before']['profile'])
        if current['profile'] != entry['before']['profile']:
            raise ValueError('Restored RF Explorer profile differs from original')
        entry.update(after=current, restored=True, error=None)
    except BaseException as exc:
        entry.update(restored=False, error=str(exc) or type(exc).__name__)
        raise
    finally:
        save(path, entry)


@contextmanager
def guarded(node, port, folder):
    path = folder / 'rf-profile.json'
    if path.exists():
        prior = json.loads(path.read_bytes())
        if prior['port'] != port:
            raise ValueError('RF Explorer port differs from the saved run')
        if not prior['restored']:
            restore(node, port, path)
    before = read_profile(node, port)
    if path.exists() and before['profile']['usb_identity'] != prior['before']['profile']['usb_identity']:
        raise ValueError('RF Explorer USB identity changed since the saved run')
    save(path, dict(port=port, before=before, restored=False))
    try:
        yield before['profile']['usb_identity']
    finally:
        restore(node, port, path)
