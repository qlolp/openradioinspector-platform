"""Synthetic library tests. ORI_TEST_REAL_AGE=1 also exercises the age CLI."""
from __future__ import annotations

import hashlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import zipfile

from radioinspector import field_archive as field, measurement_library as library, recovery_backup
from radioinspector.field_projection import project
from radioinspector.library_drive import LibraryDrive, DriveError, receipt, MAX_INDEX
from tests.test_field_archive import EXAMPLE, fixture_contents, line, pack


class MemoryDrive:
    def __init__(self):
        self.files = {}
        self.downloads = []
        self.fail_index = False

    def account(self):
        return 'owner-id'

    def payload_present(self, job):
        row = self.files.get(job['remote_id'])
        return row is not None and hashlib.sha256(row[1]).hexdigest() == job['sha256']

    def upload(self, path, job, persist):
        remote = job['remote_id'] or 'file-'+str(len(self.files))
        persist({'remote_id': remote, 'session_url': 'https://example.invalid/private'})
        is_index = job['key'].startswith('i-')
        data = path.read_bytes()
        assert job['sha256'] == hashlib.sha256(data).hexdigest()
        if remote in self.files:
            assert self.files[remote] == (is_index, data)
        self.files[remote] = is_index, data
        if is_index and self.fail_index:
            raise DriveError('network')  # Lost acknowledgement.

    def indexes(self):
        for key, (is_index, data) in self.files.items():
            if is_index:
                yield receipt(key, len(data), hashlib.sha256(data).hexdigest(), MAX_INDEX)

    def download(self, item, dest):
        self.downloads.append(item['remote_id'])
        data = self.files[item['remote_id']][1]
        if item['sha256'] != hashlib.sha256(data).hexdigest() or len(data) != item['bytes']:
            raise DriveError('integrity')
        dest.write_bytes(data)


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root/'state'
        self.identity = self.root/'owner'
        self.drive = MemoryDrive()
        if os.environ.get('ORI_TEST_REAL_AGE') == '1':
            from tests.private_backup_age_checks import generate_identity
            for key in (self.identity, self.root/'other'):
                generate_identity(key)
            self.recipient = subprocess.check_output(
                ['age-keygen', '-y', str(self.identity)], text=True).strip()
        else:
            self.recipient = 'age1'+'q'*58

            def encrypt(source, recipient, dest):
                dest.write_bytes(b'TEST'+source.read_bytes())

            def decrypt(source, identity, dest):
                data = source.read_bytes()
                if identity != self.identity or not data.startswith(b'TEST'):
                    raise DriveError('integrity')
                dest.write_bytes(data[4:])

            for name, replacement in [('_encrypt', encrypt), ('_decrypt', decrypt)]:
                mock = patch.object(library, name, replacement)
                mock.start()
                self.addCleanup(mock.stop)

    def test_independent_consent_and_numeric_fidelity(self):
        original, raw = fixture_contents()
        rows = [json.loads(r) for r in raw[field.MEASUREMENTS].splitlines()]
        rows[2]['measurement'].update(audio_uri='file:///secret.wav', metadata={'gps': 'SECRET'})
        rows[1]['measurement']['interval']['notes'] = 'SECRET'
        raw[field.MEASUREMENTS] = b''.join(map(line, rows))
        original['streams'][0]['settings']['comment'] = 'SECRET'
        source = self.root/'source.orifield'
        pack(source, original, raw)
        before = source.read_bytes()
        for gps in (False, True):
            for notes in (False, True):
                with tempfile.TemporaryDirectory(dir=self.root) as tmp:
                    package, manifest = project(source, Path(tmp), gps=gps, notes=notes)
                    self.assertEqual(manifest['files'][field.TRACK]['records'], int(gps))
                    content = package.read_bytes()
                    for word in (b'SECRET', b'secret.wav', b'Synthetic receiver reconnect'):
                        self.assertNotIn(word, content)
                    self.assertEqual(b'fix-1' in content, gps)
                    self.assertEqual(b'Synthetic marker' in content, notes)
                    with zipfile.ZipFile(package) as archive:
                        _, sweep, obs = [json.loads(r)['measurement'] if i else None for i, r in
                                         enumerate(archive.read(field.MEASUREMENTS).splitlines())]
                    self.assertEqual(struct.pack('4d', *sweep['levels']),
                                     struct.pack('4d', *rows[1]['measurement']['levels']))
                    self.assertIsNone(obs['audio_uri'])
                    self.assertEqual((obs['frequency_hz'], obs['level_unit']), (100000003, 's_meter_count'))
        self.assertEqual(source.read_bytes(), before)

    def test_resume_lost_acknowledgment_and_restore_on_fresh_machine(self):
        state = self.state
        add = lambda: library.enqueue(state, EXAMPLE, self.recipient)
        self.assertEqual(add(), {'pending': 1, 'uploaded': 0, 'duplicate': False})
        self.assertTrue(add()['duplicate'])
        self.assertFalse((state/'queue.sqlite').exists())
        self.assertFalse((state/'library-v1'/'snapshot-stage').exists())
        self.drive.fail_index = True
        with self.assertRaisesRegex(DriveError, 'network'):
            library.retry(state, drive=self.drive)
        self.assertEqual(library.status(state)['pending'], 1)
        self.drive.fail_index = False
        self.assertEqual(library.retry(state, drive=self.drive), {'pending': 0, 'uploaded': 1})
        self.assertTrue(add()['duplicate'])
        self.assertEqual(len(self.drive.files), 2)
        if os.environ.get('ORI_TEST_REAL_AGE') == '1':
            for _, data in self.drive.files.values():
                self.assertTrue(data.startswith(b'age-encryption.org/v1'))
                self.assertNotIn(b'fixture', data)
        fresh = self.root/'fresh'
        listing = library.catalog(fresh, self.identity, drive=self.drive)
        self.assertEqual(self.drive.downloads, ['file-1'])
        entry, = listing['entries']
        self.assertEqual(entry['observations'], 1)
        out = self.root/'local.orifield'
        args = (fresh, entry['file_id'], self.identity, out)
        library.download(*args, drive=self.drive)
        self.assertEqual(field.validate(out)['files'][field.TRACK]['records'], 0)
        self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), entry['sha256'])
        with self.assertRaises(FileExistsError):
            library.download(*args, drive=self.drive)

    def test_wrong_identity_and_tampering_do_not_publish(self):
        library.enqueue(self.state, EXAMPLE, self.recipient, notes=True)
        library.retry(self.state, drive=self.drive)
        out = self.root/'out'
        wrong = self.root/'other'
        self.assertEqual(library.catalog(self.state, wrong, drive=self.drive),
                         {'entries': [], 'unreadable': 1})
        with self.assertRaises(DriveError):
            library.download(self.state, 'file-1', wrong, out, drive=self.drive)
        self.drive.files['file-0'] = False, b'forged'
        with self.assertRaises(DriveError):
            library.download(self.state, 'file-1', self.identity, out, drive=self.drive)
        self.assertFalse(out.exists())

    def test_bad_input_and_corrupt_queue_never_publish(self):
        bad = self.root/'bad'
        bad.write_bytes(b'broken')
        with self.assertRaises(ValueError):
            library.enqueue(self.state, bad, self.recipient)
        self.assertEqual(library.status(self.state)['pending'], 0)
        library.enqueue(self.state, EXAMPLE, self.recipient)
        blob, = (self.state/'library-v1'/'queue').glob('*.age')
        blob.write_bytes(b'broken')
        with self.assertRaisesRegex(DriveError, 'integrity'):
            library.retry(self.state, drive=self.drive)
        self.assertEqual(self.drive.files, {})

    def test_explicit_offline_copy_requires_identity_and_valid_ciphertext(self):
        library.enqueue(self.state, EXAMPLE, self.recipient)
        library.retry(self.state, drive=self.drive)
        cache = library.OfflineLibrary(self.state)
        args = (self.state, 'file-1', self.identity)
        self.assertEqual(library.catalog(self.state, self.identity, drive=cache)['entries'], [])
        library.download(*args, self.root/'first', drive=self.drive, keep_offline=True)
        self.assertEqual(len(list(cache.root.glob('*.age'))), 2)
        self.assertFalse(list(cache.root.glob('*.orifield')))
        with patch.object(LibraryDrive, '_request', side_effect=AssertionError('network')):
            with patch('sys.stdout', new_callable=StringIO) as out:
                result = recovery_backup.main(['library', '--state', str(self.state), 'list',
                                               '--offline', '--identity', str(self.identity)])
            self.assertEqual(result, 0)
            self.assertEqual(json.loads(out.getvalue())['entries'][0]['file_id'], 'file-1')
            library.download(*args, self.root/'second', drive=cache)
        self.assertEqual((self.root/'first').read_bytes(), (self.root/'second').read_bytes())
        for path in cache.root.glob('*.age'):
            path.write_bytes(b'corrupt')
        with self.assertRaises(DriveError):
            library.download(*args, self.root/'never', drive=cache)
        self.assertFalse((self.root/'never').exists())

    def test_retry_rechecks_owner_and_payload_before_publishing_index(self):
        library.enqueue(self.state, EXAMPLE, self.recipient)
        self.drive.fail_index = True
        with self.assertRaisesRegex(DriveError, 'network'):
            library.retry(self.state, drive=self.drive)
        self.drive.fail_index = False
        with patch.object(self.drive, 'account', return_value='another-account'):
            with self.assertRaisesRegex(DriveError, 'authorization'):
                library.retry(self.state, drive=self.drive)
        del self.drive.files['file-0']
        with self.assertRaisesRegex(DriveError, 'integrity'):
            library.retry(self.state, drive=self.drive)
        self.assertEqual(library.status(self.state)['pending'], 1)

    def test_index_cannot_hide_sensitive_fields_or_override_trusted_digest(self):
        library.enqueue(self.state, EXAMPLE, self.recipient, gps=True, notes=True)
        library.retry(self.state, drive=self.drive)
        args = (self.state, 'file-1', self.identity, self.root/'never')
        with self.assertRaises(DriveError):
            library.download(*args, drive=self.drive, expected_index_sha256='f'*64)
        self.assertEqual(self.drive.downloads, [])
        library.download(*args[:-1], self.root/'allowed', drive=self.drive)
        original = library._index

        def misleading(*values):
            return dict(original(*values), gps=False, notes=False)

        with patch.object(library, '_index', misleading):
            with self.assertRaises(DriveError):
                library.download(*args, drive=self.drive)
        self.assertFalse(args[-1].exists())

    def _node(self):
        from radioinspector.session_store import SQLiteSessionStore
        from radioinspector.session_service import SessionService
        from tests.test_platform import session_payload
        from tests.test_persistence import sweep_payload, observation_payload

        db = self.root/'original.sqlite'
        service = SessionService(store=SQLiteSessionStore(str(db)))
        try:
            session = service.create_session(session_payload())
            service.start_session(session.id)
            sweep = sweep_payload(session.id, session.streams[0].id)
            sweep['levels'] = [-0.0, -1.0000000000000002]
            sweep['settings']['location'] = 'not-for-cloud'
            service.ingest_sweep(sweep)
            observation = observation_payload(session.id, session.streams[1].id)
            observation['audio_uri'] = 'file:///not-for-cloud.wav'
            service.ingest_observation(observation)
            service.stop_session(session.id)
            other = service.create_session(session_payload())
            service.start_session(other.id)
            service.ingest_sweep(sweep_payload(other.id, other.streams[0].id, 5))
        finally:
            service.close()
        bundle = self.root/'sealed'
        manifest = recovery_backup.create_backup(db, bundle)
        return bundle, session.id, other.id, manifest['archive']['sha256']

    def test_single_stopped_node_session_without_devices_or_adjacent_records(self):
        bundle, selected, active, digest = self._node()
        before = recovery_backup._digest(bundle/'archive.sqlite')
        with patch('sys.stdout', new_callable=StringIO) as out:
            self.assertEqual(recovery_backup.main(['library', 'sessions', '--backup', str(bundle)]), 0)
        listing = json.loads(out.getvalue())
        self.assertEqual([row['id'] for row in listing['sessions']], [selected])
        self.assertEqual(listing['snapshot_sha256'], digest)
        with patch('sys.stdout', new_callable=StringIO) as out:
            result = recovery_backup.main(['library', '--state', str(self.state), 'enqueue-session',
                                           '--backup', str(bundle), '--session-id', selected,
                                           '--expected-snapshot-sha256', digest, '--recipient', self.recipient])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(out.getvalue())['pending'], 1)
        self.assertTrue(library.enqueue_session(self.state, bundle, selected, self.recipient)['duplicate'])
        library.retry(self.state, drive=self.drive)
        output = self.root/'desktop.orifield'
        library.download(self.state, 'file-1', self.identity, output, drive=self.drive)
        self.assertEqual(recovery_backup._digest(bundle/'archive.sqlite'), before)
        manifest = field.validate(output)
        self.assertEqual((manifest['sweep_count'], manifest['observation_count']), (1, 1))
        for secret in [b'not-for-cloud', b'/dev/tty', active.encode(), b'sweep-5']:
            self.assertNotIn(secret, output.read_bytes())
        with zipfile.ZipFile(output) as z:
            _, sweep, obs = z.read(field.MEASUREMENTS).splitlines()
        self.assertEqual(struct.pack('2d', *json.loads(sweep)['measurement']['levels']),
                         struct.pack('2d', -0.0, -1.0000000000000002))
        self.assertEqual(json.loads(obs)['measurement']['level_unit'], 's_meter_count')

    def test_running_missing_changed_and_damaged_snapshots_do_not_enqueue(self):
        bundle, selected, active, digest = self._node()
        for session, expected in [(active, digest), ('absent', digest), (selected, '0'*64)]:
            with self.assertRaises(ValueError):
                library.enqueue_session(self.state, bundle, session, self.recipient, expected=expected)
        with (bundle/'archive.sqlite').open('ab') as target:
            target.write(b'damaged fixture')
        with self.assertRaises(ValueError):
            library.enqueue_session(self.state, bundle, selected, self.recipient)
        self.assertEqual(library.status(self.state), {'pending': 0, 'uploaded': 0})

    def test_cli_status_has_no_owner_details(self):
        with patch('sys.stdout', new_callable=StringIO) as out:
            result = recovery_backup.main(['library', '--state', str(self.state), 'status'])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(out.getvalue()), {'uploaded': 0, 'pending': 0})


class PageTests(unittest.TestCase):
    @staticmethod
    def reply(page):
        response = BytesIO(json.dumps(page).encode())
        response.status = 200
        return response

    def test_paginated_discovery_and_private_metadata(self):
        drive = LibraryDrive(lambda: 'unused')
        meta = drive._metadata({'key': 'i-123', 'remote_id': 'id', 'session_id': 'SECRET'})
        self.assertEqual(meta['appProperties'], {'ori_library_v1': 'index'})
        self.assertNotIn('SECRET', str(meta))
        file = {'id': 'item_1', 'size': '10', 'sha256Checksum': '0'*64}
        pages = [self.reply({'files': [], 'nextPageToken': 'a+/='}),
                 self.reply({'files': [file, file]})]
        with patch.object(drive, '_request', side_effect=pages) as request:
            self.assertEqual(len(list(drive.indexes())), 1)
        params = parse_qs(urlsplit(request.call_args.args[1]).query)
        self.assertEqual(params['pageToken'], ['a+/='])
        self.assertIn('trashed = false', params['q'][0])

    def test_bad_record_does_not_mask_other_sessions(self):
        drive = LibraryDrive(lambda: 'unused')
        page = {'files': [{'size': '999999999'}, {'size': '5', 'id': 'ok', 'sha256Checksum': '1'*64}]}
        with patch.object(drive, '_request', return_value=self.reply(page)):
            bad, good = drive.indexes()
        self.assertIsNone(bad)
        self.assertEqual(good['remote_id'], 'ok')
        with patch.object(drive, '_request', return_value=self.reply({'user': {'permissionId': '123'}})):
            self.assertEqual(drive.account(), '123')

    def test_incomplete_search_and_page_cycle_fail_closed(self):
        drive = LibraryDrive(lambda: 'unused')
        for case in ({'files': [], 'incompleteSearch': True}, {'files': [], 'nextPageToken': 'x'}):
            with patch.object(drive, '_request', side_effect=[self.reply(case), self.reply(case)]):
                with self.assertRaises(DriveError):
                    list(drive.indexes())
