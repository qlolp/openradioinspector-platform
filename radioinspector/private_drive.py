"""Google Drive v3 binary objects in My Drive with durable resumable sessions."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from . import recovery_backup


class DriveError(Exception):
    """Arguments contain only a public status code."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(req):
    try:
        return build_opener(_NoRedirect).open(req, timeout=45)
    except HTTPError as error:
        return error
    except (URLError, OSError, http.client.HTTPException):
        raise DriveError('network') from None


def read_json(response):
    data = response.read(1048577)
    if len(data) > 1048576:
        raise DriveError('unavailable')
    try:
        return json.loads(data) if data else {}
    except (ValueError, UnicodeError):
        raise DriveError('unavailable') from None


def check_error(response):
    if response.status < 300:
        return
    if response.status == 403:
        try:
            reasons = {e.get('reason') for e in read_json(response).get('error', {}).get('errors', [])}
        except (DriveError, ValueError, AttributeError, TypeError):
            reasons = set()
        if 'storageQuotaExceeded' in reasons:
            raise DriveError('quota')
        if reasons & {'rateLimitExceeded','userRateLimitExceeded','dailyLimitExceeded'}:
            raise DriveError('network')
        raise DriveError('authorization')
    if response.status == 401:
        raise DriveError('authorization')
    if response.status in (408, 429) or response.status >= 500:
        raise DriveError('network')
    raise DriveError('unavailable')


class Drive:
    def __init__(self, token, *, base='https://www.googleapis.com', chunk_bytes=4*1024**2):
        self.token = token
        self.base = base
        self.chunk_bytes = chunk_bytes

    def _request(self, method, url, body=None, **headers):
        # Location is a bearer-like capability. Never forward credentials to
        # redirects, an unexpected origin, or a URL supplied by an archive.
        target = urlsplit(url)
        origin = urlsplit(self.base)
        if ((target.scheme, target.netloc) != (origin.scheme, origin.netloc)
                or target.username or target.password or target.fragment):
            raise DriveError('unavailable')
        headers['Authorization'] = 'Bearer ' + self.token()
        return request(Request(url, method=method, headers=headers, data=body))

    def _verified(self, job):
        url = self.base+'/drive/v3/files/'+quote(job['remote_id'], safe='')
        with self._request('GET', url+'?fields=id,size,sha256Checksum,trashed') as reply:
            if reply.status == 404:
                return False
            check_error(reply)
            meta = read_json(reply)
        if (meta.get('id') != job['remote_id'] or meta.get('size') != str(job['bytes'])
                or meta.get('trashed') is not False):
            raise DriveError('integrity')
        digest = meta.get('sha256Checksum')
        if digest is None:
            digest = self._read_media(url, job['bytes'])
        if digest != job['sha256']:
            raise DriveError('integrity')
        return True

    def _read_media(self, url, expected_size, destination=None):
        with self._request('GET', url+'?alt=media') as reply:
            check_error(reply)
            hashed = hashlib.sha256()
            size = 0
            for block in iter(lambda: reply.read(recovery_backup.CHUNK_BYTES), b''):
                size += len(block)
                if size > expected_size:
                    raise DriveError('integrity')
                hashed.update(block)
                if destination is not None:
                    destination.write(block)
            if size != expected_size:
                raise DriveError('integrity')
            return hashed.hexdigest()

    def download(self, receipt, destination):
        destination = Path(destination).expanduser().absolute()
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(destination)
        remote_id = receipt.get('remote_id')
        size = receipt.get('bytes')
        digest = receipt.get('sha256')
        if (not isinstance(remote_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', remote_id)
                or type(size) is not int or size < 1
                or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)):
            raise DriveError('integrity')
        url = self.base+'/drive/v3/files/'+remote_id
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.ori-download-') as tmp:
            staged = Path(tmp)/'verified.age'
            with staged.open('xb') as target:
                if self._read_media(url, size, target) != digest:
                    raise DriveError('integrity')
                target.flush()
                os.fsync(target.fileno())
            staged.chmod(0o600)
            os.link(staged, destination)
            recovery_backup._sync_directory(destination.parent)

    def _metadata(self, job):
        return {'id':job['remote_id'], 'name':job['key']+'.age','mimeType':'application/octet-stream'}

    def _start(self, job):
        metadata = self._metadata(job)
        with self._request('POST', self.base+'/upload/drive/v3/files?uploadType=resumable',
                           json.dumps(metadata).encode(), **{'Content-Type':'application/json; charset=UTF-8',
                           'X-Upload-Content-Type':'application/octet-stream',
                           'X-Upload-Content-Length':str(job['bytes'])}) as reply:
            if reply.status == 409 and self._verified(job):
                return None
            check_error(reply)
            location = reply.headers.get('Location')
            if not location:
                raise DriveError('unavailable')
            return location

    @staticmethod
    def _offset(reply, size):
        advertised = reply.headers.get('Range')
        if advertised is None:
            return 0
        match = re.fullmatch(r'bytes=0-(\d+)', advertised)
        if not match or int(match[1]) >= size:
            raise DriveError('integrity')
        return int(match[1]) + 1

    def upload(self, path, job, persist):
        # Persist the generated ID before any create attempt. A lost final
        # acknowledgement is settled by looking up the original object.
        def save(**values):
            persist(values)
            job.update(values)

        if not job.get('remote_id'):
            url = self.base+'/drive/v3/files/generateIds?count=1&space=drive&type=files'
            with self._request('GET', url) as reply:
                check_error(reply)
                ids = read_json(reply).get('ids')
                if not isinstance(ids, list) or len(ids) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]+', ids[0]):
                    raise DriveError('unavailable')
                save(remote_id=ids[0])
        if self._verified(job):
            return
        size = job['bytes']
        offset = 0
        session = job.get('session_url')
        if session:
            with self._request('PUT', session, b'', **{'Content-Range':f'bytes */{size}'}) as reply:
                if reply.status == 308:
                    offset = self._offset(reply, size)
                elif reply.status in (404, 410):
                    save(session_url=None)
                    session = None
                else:
                    check_error(reply)
                    if self._verified(job):
                        return
                    raise DriveError('network')
        if not session:
            session = self._start(job)
            if session is None:
                return
            save(session_url=session)
        with path.open('rb') as blob:
            while offset < size:
                blob.seek(offset)
                chunk = blob.read(min(self.chunk_bytes, size-offset))
                if not chunk:
                    raise DriveError('integrity')
                end = offset + len(chunk)
                headers = {'Content-Type':'application/octet-stream','Content-Range':f'bytes {offset}-{end-1}/{size}'}
                with self._request('PUT', session, chunk, **headers) as reply:
                    if reply.status == 308:
                        received = self._offset(reply, size)
                        if received <= offset or received > end:
                            raise DriveError('network')
                        offset = received
                    else:
                        check_error(reply)
                        break
        if not self._verified(job):
            raise DriveError('network')
