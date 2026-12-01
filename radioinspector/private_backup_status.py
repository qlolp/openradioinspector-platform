"""Public status receipt shared with the private uploader. Never read its OAuth state."""
from datetime import datetime
import json
import os
from pathlib import Path
import stat

_ERRORS = frozenset(('authorization', 'quota', 'network', 'source', 'encryption',
                     'integrity', 'storage', 'unavailable'))
_LIMIT = 4096


def read_status(directory):
    """Return only display-safe fields, raising ValueError for an unreadable receipt."""
    blank = dict(configured=False, pending=0, last_uploaded_utc=None,
                 last_restored_utc=None, last_error=None)
    if directory is None:
        return blank
    path = Path(directory) / 'public-status.json'
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError('Invalid backup status')
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(path, flags), 'rb') as source:
            data = source.read(_LIMIT + 1)
    except FileNotFoundError:
        return blank
    if len(data) > _LIMIT:
        raise ValueError('Invalid backup status')
    receipt = json.loads(data)
    if not isinstance(receipt, dict) or not blank.keys() <= receipt.keys():
        raise ValueError('Invalid backup status')
    config, pending = receipt['configured'], receipt['pending']
    if type(config) is not bool or type(pending) is not int or not 0 <= pending < 2**53:
        raise ValueError('Invalid backup status')
    result = dict(blank, configured=config, pending=pending)
    for key in ('last_uploaded_utc', 'last_restored_utc'):
        stamp = receipt[key]
        if stamp is not None:
            if not isinstance(stamp, str) or not 20 <= len(stamp) <= 40 or 'T' not in stamp:
                raise ValueError('Invalid backup timestamp')
            if datetime.fromisoformat(stamp.replace('Z', '+00:00')).utcoffset() is None:
                raise ValueError('Invalid backup timestamp')
            result[key] = stamp
    error = receipt['last_error']
    if error is not None:
        result['last_error'] = error if isinstance(error, str) and error in _ERRORS else 'unavailable'
    return result
