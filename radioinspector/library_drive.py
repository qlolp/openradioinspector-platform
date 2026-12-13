"""Drive transport for immutable, independently encrypted library objects."""
from __future__ import annotations

import re
from urllib.parse import urlencode

from .private_drive import Drive, DriveError, check_error, read_json

MAX_INDEX = 512 * 1024


def receipt(remote_id, size, digest, maximum):
    if not (isinstance(remote_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,256}', remote_id)
            and type(size) is int and 0 < size <= maximum
            and isinstance(digest, str) and re.fullmatch('[a-f0-9]{64}', digest)):
        raise DriveError('integrity')
    return {'remote_id': remote_id, 'bytes': size, 'sha256': digest}


class LibraryDrive(Drive):
    def _metadata(self, job):
        meta = super()._metadata(job)
        meta['appProperties'] = {'ori_library_v1': 'index' if job['key'].startswith('i-') else 'data'}
        return meta

    def account(self):
        with self._request('GET', self.base+'/drive/v3/about?fields=user(permissionId)') as reply:
            check_error(reply)
            data = read_json(reply)
        user = data.get('user') if isinstance(data, dict) else None
        value = user.get('permissionId') if isinstance(user, dict) else None
        if not isinstance(value, str) or not value:
            raise DriveError('authorization')
        return value

    def payload_present(self, job):
        return self._verified(job)

    def indexes(self):
        params = {'q': "trashed = false and appProperties has { key='ori_library_v1' and value='index' }",
                  'spaces': 'drive', 'corpora': 'user', 'pageSize': 100,
                  'fields': 'nextPageToken,incompleteSearch,files(id,size,sha256Checksum)'}
        pages = set()
        seen = set()
        while True:
            with self._request('GET', self.base+'/drive/v3/files?'+urlencode(params)) as reply:
                check_error(reply)
                page = read_json(reply)
            if (not isinstance(page, dict) or page.get('incompleteSearch', False) is not False
                    or not isinstance(page.get('files'), list)):
                raise DriveError('unavailable')
            for item in page['files']:
                if not isinstance(item, dict) or not re.fullmatch(r'[0-9]{1,9}', str(item.get('size'))):
                    yield None
                    continue
                try:
                    row = receipt(item.get('id'), int(item['size']), item.get('sha256Checksum'), MAX_INDEX)
                except DriveError:
                    yield None
                    continue
                if row['remote_id'] not in seen:
                    seen.add(row['remote_id'])
                    yield row
            token = page.get('nextPageToken')
            if token is None:
                return
            if not isinstance(token, str) or not token or token in pages or len(pages) >= 10000:
                raise DriveError('unavailable')
            pages.add(token)
            params['pageToken'] = token
