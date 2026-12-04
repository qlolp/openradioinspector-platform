"""Synthetic node snapshots and Drive resumable HTTP. Never contact Google."""
from contextlib import closing
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from radioinspector.panorama import PanoramaStore
from radioinspector.session_store import SQLiteSessionStore
from tests.test_compact_panorama_events import record


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('radioinspector.private_bundle'),
                             'Missing full private backup bundle')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_signals_snapshot_uses_platform_file_identity(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from radioinspector import _sealed_archive_source as sealed, private_bundle

        source = self.root / "signals.json"
        source.write_bytes(b'{"signals":[]}')
        stat = source.stat()
        fields = {key: getattr(stat, key) for key in
                  ("st_mode", "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")}
        for platform, changed, accepted in (("nt", "st_ctime_ns", True),
                                            ("posix", "st_ctime_ns", False),
                                            ("nt", "st_ino", False), ("nt", "st_mtime_ns", False)):
            with self.subTest(platform=platform, changed=changed):
                after = SimpleNamespace(**{**fields, changed: fields[changed] + 1})
                target = self.root / f"{platform}-{changed}"
                with patch.object(Path, "lstat", return_value=after), \
                        patch.object(sealed, "os", SimpleNamespace(name=platform)):
                    if accepted:
                        private_bundle._copy_signals(source, target)
                        self.assertEqual(target.read_bytes(), source.read_bytes())
                    else:
                        with self.assertRaisesRegex(ValueError, "Signals changed"):
                            private_bundle._copy_signals(source, target)

    def test_sealed_wal_rows_and_only_registered_legacy_files_are_indexed(self):
        from radioinspector.private_bundle import build
        for version in (6, 7):
            with self.subTest(version=version):
                root = self.root / str(version)
                root.mkdir()
                pan = root / 'survey.pan'
                signals = root / 'signals.json'
                signals.write_text('{"signals":[]}')
                (root / 'unregistered.pan').write_bytes(b'never include')
                with closing(SQLiteSessionStore(str(root/'live.db'),
                             compact_sweep_events=(version == 7))) as store, PanoramaStore(pan) as legacy:
                    record(store)
                    with legacy._conn:
                        legacy._conn.execute("INSERT INTO panorama_meta VALUES ('private','marker')")
                    result = root/'sealed'
                    manifest = build(root/'live.db', [pan], result)
                self.assertEqual(manifest['canonical']['schema'], version)
                self.assertEqual(manifest['canonical']['event_watermark'], 2)
                self.assertEqual({entry['path'] for entry in manifest['files']}, {
                    'recovery/archive.sqlite', 'recovery/manifest.json', 'recovery/artifacts.ndjson',
                    'workspaces/0001/workspace.pan', 'workspaces/0001/signals.json'})
                with closing(sqlite3.connect(result/'workspaces/0001/workspace.pan')) as db:
                    self.assertEqual(db.execute("SELECT value FROM panorama_meta WHERE key='private'").fetchone(),
                                     ('marker',))
                self.assertEqual((result/'workspaces/0001/signals.json').read_bytes(), signals.read_bytes())
                self.assertFalse(any(p.name.endswith(('-wal','-shm')) for p in result.rglob('*')))



class DriveTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(importlib.util.find_spec('radioinspector.private_drive'),
                             'Missing restartable Drive transport')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.content = b'x'*262144 + b'last chunk'
        self.data = bytearray()
        self.finished = False
        self.drop = 'partial'
        self.tamper = False
        self.created = []
        self.id_count = 0
        self.code = None
        self.sha_field = True
        self.expire_session = False
        case = self

        class Drive(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, result=None, **headers):
                self.send_response(code)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                if result is not None:
                    self.wfile.write(json.dumps(result).encode())

            def do_GET(self):
                path = urlsplit(self.path)
                self.assert_token()
                if case.code:
                    self.reply(case.code, {'error':{'errors':[{'reason':'storageQuotaExceeded'}]}})
                elif path.path.endswith('/generateIds'):
                    case.id_count += 1
                    self.reply(200, {'ids':['remotefile']})
                elif path.path != '/drive/v3/files/remotefile' or not case.finished:
                    self.reply(404)
                elif parse_qs(path.query).get('alt') == ['media']:
                    self.reply(200)
                    self.wfile.write(bytes(case.data))
                else:
                    result = {'id':'remotefile','size':str(len(case.data)),'trashed':False}
                    if case.sha_field:
                        result['sha256Checksum'] = ('0'*64 if case.tamper else hashlib.sha256(case.data).hexdigest())
                    self.reply(200, result)

            def assert_token(self):
                case.assertEqual(self.headers.get('Authorization'), 'Bearer synthetic')

            def do_POST(self):
                self.assert_token()
                case.assertEqual(self.path, '/upload/drive/v3/files?uploadType=resumable')
                obj = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                case.created.append(obj)
                self.reply(200, Location=case.base+'/upload/session?upload_id=opaque')

            def do_PUT(self):
                self.assert_token()
                case.assertEqual(self.path, '/upload/session?upload_id=opaque')
                header = self.headers['Content-Range']
                if header.startswith('bytes */') and case.expire_session:
                    case.expire_session = False
                    case.data.clear()
                    self.reply(410)
                    return
                if header.startswith('bytes */'):
                    self.reply(308, **({'Range': f'bytes=0-{len(case.data)-1}'} if case.data else {}))
                    return
                body = self.rfile.read(int(self.headers['Content-Length']))
                case.assertEqual(header, f'bytes {len(case.data)}-{len(case.data)+len(body)-1}/{len(case.content)}')
                case.data.extend(body)
                case.finished = len(case.data) == len(case.content)
                if case.drop == ('complete' if case.finished else 'partial'):
                    case.drop = None
                    self.connection.shutdown(2)
                    return
                self.reply(200 if case.finished else 308, **{'Range':f'bytes=0-{len(case.data)-1}'})

        self.server = ThreadingHTTPServer(('127.0.0.1',0), Drive)
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        self.file = self.root/'opaque.age'
        self.file.write_bytes(self.content)
        self.job = {'key':'opaque','bytes':len(self.content),'sha256':hashlib.sha256(self.content).hexdigest(),
                    'remote_id':None,'session_url':None}

    def deliver(self):
        from radioinspector.private_drive import Drive
        drive = Drive(lambda: 'synthetic', base=self.base, chunk_bytes=262144)
        drive.upload(self.file, self.job.copy(), self.job.update)

    def test_interrupted_chunk_and_lost_final_ack_resume_without_duplicates(self):
        from radioinspector.private_drive import DriveError
        with self.assertRaisesRegex(DriveError,'network'):
            self.deliver()
        self.assertEqual(len(self.data),262144)
        self.drop = 'complete'
        with self.assertRaisesRegex(DriveError,'network'):
            self.deliver()
        self.assertTrue(self.finished)
        self.sha_field = False  # force streaming readback when Drive omits SHA-256
        self.deliver()
        self.assertEqual(self.data, self.content)
        self.assertEqual(self.id_count, 1)
        self.assertEqual(self.created, [{'id':'remotefile','name':'opaque.age','mimeType':'application/octet-stream'}])

    def test_fresh_processes_finish_the_same_queued_ciphertext_after_two_lost_replies(self):
        from radioinspector.private_backup import _state, status
        import subprocess
        import sys
        state = self.root/'state'
        with _state(state) as db, db:
            db.execute('INSERT INTO jobs(key,created,bytes,sha256,preparing) VALUES(?,?,?,?,0)',
                       ('opaque','2000-01-01',len(self.content),hashlib.sha256(self.content).hexdigest()))
            (state/'queue/opaque.age').write_bytes(self.content)
        script = """
import sys
from radioinspector.private_backup import operate
from radioinspector.private_drive import Drive, DriveError
try:
    operate(sys.argv[1], 'retry', drive=Drive(lambda: 'synthetic', base=sys.argv[2], chunk_bytes=262144))
except DriveError as error:
    sys.exit(str(error))
"""
        def run_process():
            return subprocess.run([sys.executable,'-c',script,str(state),self.base], capture_output=True)

        self.assertNotEqual(run_process().returncode, 0)
        self.assertEqual(status(state)['last_error'], 'network')
        self.assertEqual(status(state)['pending'], 1)
        self.drop = 'complete'
        self.assertNotEqual(run_process().returncode, 0)
        self.assertIsNone(status(state)['last_uploaded_utc'])
        self.assertEqual(run_process().returncode, 0)
        self.assertEqual(self.id_count, 1)
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.data, self.content)
        self.assertEqual(status(state)['pending'], 0)
        self.assertIsNotNone(status(state)['last_uploaded_utc'])
        self.assertFalse((state/'queue/opaque.age').exists())

    def test_expired_session_restarts_with_the_same_persisted_drive_file_id(self):
        from radioinspector.private_drive import DriveError
        with self.assertRaisesRegex(DriveError, 'network'):
            self.deliver()
        self.expire_session = True
        self.deliver()
        self.assertEqual(self.id_count, 1)
        self.assertEqual([obj['id'] for obj in self.created], ['remotefile', 'remotefile'])
        self.assertEqual(self.data, self.content)

    def test_download_by_exported_receipt_verifies_all_bytes_before_publication(self):
        from radioinspector.private_drive import Drive, DriveError
        from radioinspector import private_backup
        self.assertTrue(hasattr(private_backup,'download'), 'Missing owner retrieval by verified receipt')
        drive = Drive(lambda: 'synthetic', base=self.base)
        self.finished = True
        self.data.extend(self.content)
        receipts = self.root/'owner-receipts.json'
        receipts.write_text(json.dumps([{'key':'opaque','remote_id':'remotefile','bytes':len(self.content),
                                         'sha256':hashlib.sha256(self.content).hexdigest()}]))
        state = self.root/'clean-owner'
        downloaded = self.root/'new.age'
        private_backup.download(state, 'remotefile', downloaded, receipts, drive=drive)
        self.assertEqual(downloaded.read_bytes(), self.content)
        with self.assertRaises(FileExistsError):
            private_backup.download(state, 'remotefile', downloaded, receipts, drive=drive)
        self.data[-1] ^= 1
        bad = self.root/'bad.age'
        with self.assertRaisesRegex(DriveError, 'integrity'):
            private_backup.download(state, 'remotefile', bad, receipts, drive=drive)
        self.assertFalse(bad.exists())
        self.assertIsNone(private_backup.status(state)['last_restored_utc'])

    def test_remote_tampering_quota_and_revocation_are_distinct(self):
        from radioinspector.private_drive import DriveError
        self.drop = None
        self.tamper = True
        with self.assertRaisesRegex(DriveError,'integrity'):
            self.deliver()
        for code, reason in ((403,'quota'),(401,'authorization')):
            self.code = code
            with self.assertRaisesRegex(DriveError,reason):
                self.deliver()


class ConsentTests(unittest.TestCase):
    def test_loopback_requires_state_and_uses_s256_and_drive_file_only(self):
        self.assertIsNotNone(importlib.util.find_spec('radioinspector.private_oauth'),
                             'Missing installed-app owner consent')
        from radioinspector.private_oauth import authorize
        import base64
        import urllib.error
        import urllib.request
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)/'state'
            state.mkdir()
            client = Path(tmp)/'desktop.json'
            client.write_text(json.dumps({'installed': {'client_id':'client','client_secret':'test'}}))
            observed = {}
            completed = threading.Event()

            def browser(url):
                def callback():
                    query = parse_qs(urlsplit(url).query)
                    observed.update(query)
                    redirect = query['redirect_uri'][0]
                    try:
                        urllib.request.urlopen(redirect+'?state=wrong&code=bad').close()
                    except urllib.error.HTTPError as error:
                        observed['invalid'] = error.code
                    with urllib.request.urlopen(redirect+'?state='+query['state'][0]+'&code=good'):
                        completed.set()
                threading.Thread(target=callback, daemon=True).start()
                return True

            def exchange(fields):
                self.assertEqual(fields['grant_type'], 'authorization_code')
                self.assertEqual(fields['code'], 'good')
                challenge = base64.urlsafe_b64encode(hashlib.sha256(fields['code_verifier'].encode()).digest())
                self.assertEqual(challenge.rstrip(b'=').decode(), observed['code_challenge'][0])
                return {'refresh_token':'synthetic-refresh','access_token':'short-lived',
                        'scope':'https://www.googleapis.com/auth/drive.file'}

            authorize(state, client, browser=browser, exchange=exchange)
            self.assertTrue(completed.wait(2))
            self.assertEqual(observed['scope'], ['https://www.googleapis.com/auth/drive.file'])
            self.assertEqual(observed['code_challenge_method'], ['S256'])
            self.assertEqual(observed['invalid'], 400)
            self.assertNotIn('short-lived', (state/'oauth.json').read_text())
            if os.name == 'posix':
                self.assertEqual((state/'oauth.json').stat().st_mode & 0o077, 0)


class FailureTests(unittest.TestCase):
    def test_storage_shortage_still_drains_previously_captured_jobs(self):
        from radioinspector.private_backup import _state, _set, operate, status
        from radioinspector.private_drive import DriveError
        from unittest.mock import patch
        import errno

        class Transport:
            def upload(self, path, job, persist):
                if path.read_bytes() != b'ciphertext':
                    raise AssertionError('wrong queued bytes')

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with _state(state) as db, db:
                _set(db, config={'source':'dummy','recipient':'dummy','pans':[]})
                db.execute('INSERT INTO jobs(key,created,bytes,sha256,preparing) VALUES(?,?,?,?,0)',
                           ('previous','2000-01-01',10,hashlib.sha256(b'ciphertext').hexdigest()))
            (state/'queue/previous.age').write_bytes(b'ciphertext')
            with patch('radioinspector.private_backup._capture', side_effect=OSError(errno.ENOSPC, 'disk full')):
                with self.assertRaisesRegex(DriveError, 'storage'):
                    operate(state, 'tick', drive=Transport())
            self.assertEqual(status(state)['pending'], 0)
            self.assertIsNotNone(status(state)['last_uploaded_utc'])
            self.assertEqual(status(state)['last_error'], 'storage')

    def test_recovery_finishes_registered_ciphertext_rename_after_process_death(self):
        from radioinspector.private_backup import _state, status
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with _state(state) as db, db:
                scratch = state/'snapshot-stage'
                scratch.mkdir()
                (scratch/'complete.age').write_bytes(b'ciphertext')
                db.execute('INSERT INTO jobs(key,created,bytes,sha256) VALUES(?,?,?,?)',
                           ('complete','2000-01-01',10,hashlib.sha256(b'ciphertext').hexdigest()))
            with _state(state):
                self.assertEqual((state/'queue/complete.age').read_bytes(), b'ciphertext')
                self.assertFalse(scratch.exists())
            self.assertEqual(status(state)['pending'], 1)

    def test_insufficient_snapshot_space_reserves_room_for_canonical_writer(self):
        from radioinspector.private_backup import _state, _set, operate, status
        from radioinspector.private_drive import DriveError
        from unittest.mock import patch
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root/'state'
            source = root/'canonical'
            with closing(SQLiteSessionStore(str(source))) as store:
                record(store)
                with _state(state) as db, db:
                    _set(db, config={'source':str(source),'recipient':'dummy','pans':[]})
                capacity = type(shutil.disk_usage(root))(1024**3, 1024**3-1024, 1024)
                with patch('shutil.disk_usage', return_value=capacity):
                    with self.assertRaisesRegex(DriveError,'storage'):
                        operate(state, 'enqueue')
            self.assertEqual(status(state)['pending'], 0)
            self.assertEqual(status(state)['last_error'], 'storage')


class MalformedPackageTests(unittest.TestCase):
    def test_creator_rejects_a_manifest_above_its_own_restore_limit(self):
        from radioinspector import private_bundle
        from unittest.mock import patch
        self.assertTrue(hasattr(private_bundle,'MAX_MANIFEST_BYTES'), 'Use the same manifest quota in both directions')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with closing(SQLiteSessionStore(str(root/'canonical'))) as store:
                record(store)
                with patch.object(private_bundle,'MAX_MANIFEST_BYTES',64), self.assertRaises(ValueError):
                    private_bundle.build(root/'canonical', [], root/'snapshot')

    def test_foreign_member_or_changed_index_is_rejected_before_owner_publication(self):
        from radioinspector.private_bundle import build, _extract
        import zipfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root/'canonical'
            sealed = root/'snapshot'
            with closing(SQLiteSessionStore(str(source))) as store:
                record(store)
                manifest = build(source, [], sealed)
            for issue in ('digest', 'traversal', 'boundary'):
                with self.subTest(issue=issue):
                    archive = root/(issue+'.zip')
                    actual = json.loads(json.dumps(manifest))
                    if issue == 'digest':
                        actual['files'][0]['sha256'] = '0'*64
                    elif issue == 'boundary':
                        actual['canonical']['event_watermark'] = 99
                    with zipfile.ZipFile(archive, 'w') as package:
                        for entry in actual['files']:
                            package.write(sealed/entry['path'], entry['path'])
                        if issue == 'traversal':
                            package.writestr('../outside', b'bad')
                            actual['files'].append({'path':'../outside','bytes':3,
                                                    'sha256':hashlib.sha256(b'bad').hexdigest()})
                        package.writestr('backup-manifest.json', json.dumps(actual))
                    destination = root/issue
                    destination.mkdir()
                    with zipfile.ZipFile(archive) as package, self.assertRaises(ValueError):
                        _extract(package, destination)
                    self.assertFalse((destination/'backup-manifest.json').exists())
                    self.assertFalse((root/'outside').exists())


class InstalledCLITests(unittest.TestCase):
    def test_archive_backup_drive_routes_to_owner_status(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable,'-m','radioinspector.recovery_backup','drive',
                                     '--state',tmp,'status'], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['pending'], 0)


class PublicReceiptTests(unittest.TestCase):
    def test_status_cli_only_returns_validated_public_fields(self):
        from radioinspector.private_backup import status
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            public = {'configured': True, 'pending': 0, 'last_uploaded_utc': None, 'last_restored_utc': None,
                      'last_error': 'synthetic-private-error', 'extra_private': 'never project'}
            (state/'public-status.json').write_text(json.dumps(public))
            projection = status(state)
            self.assertEqual(projection['last_error'], 'unavailable')
            self.assertNotIn('extra_private', projection)
            public['last_uploaded_utc'] = 'synthetic-private-string'
            (state/'public-status.json').write_text(json.dumps(public))
            with self.assertRaises(ValueError):
                status(state)
