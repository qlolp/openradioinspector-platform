"""Owner consent with Google Desktop OAuth, one-time loopback redirect and PKCE."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request
import webbrowser

from .private_drive import DriveError, read_json, request
from .recovery_backup import _sync_directory

SCOPE = 'https://www.googleapis.com/auth/drive.file'
AUTHORIZE = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_ENDPOINT = 'https://oauth2.googleapis.com/token'


def replace_json(path, value):
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix='.update-')
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as target:
            json.dump(value, target, ensure_ascii=False, allow_nan=False)
            target.flush()
            os.fsync(target.fileno())
        os.replace(name, path)
        _sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def exchange_token(fields):
    req = Request(TOKEN_ENDPOINT, data=urlencode(fields).encode(),
                  headers={'Content-Type':'application/x-www-form-urlencoded'})
    with request(req) as response:
        if response.status in (400, 401, 403):
            raise DriveError('authorization')
        if response.status != 200:
            raise DriveError('network')
        result = read_json(response)
    if result.get('scope', SCOPE).split() != [SCOPE]:
        raise DriveError('authorization')
    return result


def authorize(state, client_file, *, browser=webbrowser.open, exchange=exchange_token):
    client = json.loads(Path(client_file).read_text(encoding='utf-8'))['installed']
    creds = {key:client[key] for key in ('client_id','client_secret')}
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    answer = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *unused):
            pass  # The normal access log includes the authorization code.

        def do_GET(self):
            target = urlsplit(self.path)
            params = parse_qs(target.query)
            valid = (target.path == '/' and len(params.get('state', [])) == 1
                     and secrets.compare_digest(params['state'][0].encode(), nonce.encode()))
            if valid:
                answer['code'] = params.get('code', [''])[0]
            self.send_response(200 if valid else 400)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write(b'You may close this window.' if valid else b'Invalid authorization callback.')

    with HTTPServer(('127.0.0.1', 0), Callback) as server:
        redirect = f'http://127.0.0.1:{server.server_port}/'
        url = AUTHORIZE+'?'+urlencode({'client_id':creds['client_id'], 'response_type':'code',
            'scope':SCOPE, 'redirect_uri':redirect, 'state':nonce, 'access_type':'offline', 'prompt':'consent',
            'code_challenge':challenge, 'code_challenge_method':'S256'})
        if not browser(url):
            raise DriveError('authorization')
        server.timeout = 1
        deadline = time.monotonic() + 300
        while not answer and time.monotonic() < deadline:
            server.handle_request()
    if not answer.get('code'):
        raise DriveError('authorization')
    result = exchange({**creds, 'grant_type':'authorization_code', 'code':answer['code'],
                       'redirect_uri':redirect, 'code_verifier':verifier})
    if not result.get('refresh_token') or result.get('scope', SCOPE).split() != [SCOPE]:
        raise DriveError('authorization')
    replace_json(state/'oauth.json', {**creds, 'refresh_token':result['refresh_token']})


class AccessToken:
    def __init__(self, state):
        self.state = state
        self.token = None
        self.expires = 0

    def __call__(self):
        if self.token and time.monotonic() < self.expires:
            return self.token
        path = self.state/'oauth.json'
        if not path.is_file() or path.is_symlink() or (os.name == 'posix' and path.stat().st_mode & 0o077):
            raise DriveError('authorization')
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
            fields = {key:saved[key] for key in ('client_id','client_secret','refresh_token')}
        except (KeyError, ValueError, TypeError):
            raise DriveError('authorization') from None
        result = exchange_token({**fields,'grant_type':'refresh_token'})
        if not result.get('access_token'):
            raise DriveError('authorization')
        if result.get('refresh_token'):
            replace_json(path, {**fields, 'refresh_token': result['refresh_token']})
        self.token = result['access_token']
        self.expires = time.monotonic() + max(0, int(result.get('expires_in', 3600))-90)
        return self.token
