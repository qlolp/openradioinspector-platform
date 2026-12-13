"""System age integration gate: python -m unittest tests.private_backup_age_checks."""
from contextlib import closing
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from radioinspector.session_store import SQLiteSessionStore
from tests.test_compact_panorama_events import record


def generate_identity(path):
    """Keep X25519 fixtures compatible with both legacy and hybrid-default age."""
    help_text = subprocess.run(['age-keygen', '--help'], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT).stdout
    flags = ['-pq=false'] if b'-pq=false' in help_text else []
    subprocess.run(['age-keygen', *flags, '-o', path], check=True, capture_output=True)


class OwnerRestoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_owner_restores_on_fresh_state_and_rejects_damaged_ciphertext(self):
        from radioinspector.private_backup import configure, enqueue, restore, status
        key = self.root/'owner.key'
        generate_identity(key)
        recipient = subprocess.check_output(['age-keygen', '-y', key], text=True).strip()
        source = self.root/'archive.sqlite'
        state = self.root/'sender'
        owner = self.root/'clean'
        with closing(SQLiteSessionStore(str(source))) as store:
            record(store)
            configure(state, source, recipient, [])
            enqueue(state)
        ciphertext, = state.glob('queue/*.age')
        self.assertNotIn(b'SQLite format', ciphertext.read_bytes())
        self.assertNotIn(str(source).encode(), ciphertext.read_bytes())
        self.assertEqual(status(state)['pending'], 1)
        self.assertIsNone(status(state)['last_uploaded_utc'])
        self.assertEqual(sum(key.read_bytes() in p.read_bytes() for p in state.rglob('*') if p.is_file()), 0)
        restore(owner, ciphertext, key, self.root/'restored')
        self.assertIsNotNone(status(owner)['last_restored_utc'])
        self.assertIsNone(status(owner)['last_uploaded_utc'])
        self.assertTrue((self.root/'restored/recovery/archive.sqlite').is_file())
        with self.assertRaises(FileExistsError):
            restore(owner, ciphertext, key, self.root/'restored')
        raw = bytearray(ciphertext.read_bytes())
        raw[-1] ^= 1
        ciphertext.write_bytes(raw)
        with self.assertRaises(ValueError):
            restore(owner, ciphertext, key, self.root/'bad')
        self.assertFalse((self.root/'bad').exists())


class QueueTests(unittest.TestCase):
    def test_daily_restart_preserves_ciphertext_then_manual_shift_gets_its_own_id(self):
        self.assertIsNotNone(importlib.util.find_spec('radioinspector.private_backup'),
                             'Missing durable scheduled backup command')
        from radioinspector.private_backup import configure, operate, status
        from radioinspector.private_drive import DriveError

        class Transport:
            def __init__(self):
                self.fail = True
                self.uploads = []

            def upload(self, path, job, persist):
                if self.fail:
                    persist({'remote_id':'reserved'})
                    raise DriveError('quota')
                if self.uploads == []:
                    test.assertEqual(job['remote_id'], 'reserved')
                self.uploads.append((job['key'], hashlib.sha256(path.read_bytes()).hexdigest()))

        test = self
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root/'key'
            generate_identity(key)
            recipient = subprocess.check_output(['age-keygen', '-y', key], text=True).strip()
            state = root/'state'
            source = root/'node'
            transport = Transport()
            with closing(SQLiteSessionStore(str(source))) as store:
                record(store)
                configure(state, source, recipient, [])
                with self.assertRaisesRegex(DriveError, 'quota'):
                    operate(state, 'tick', drive=transport)
                before, = (state/'queue').glob('*.age')
                before_digest = hashlib.sha256(before.read_bytes()).hexdigest()
                self.assertEqual(status(state)['last_error'], 'quota')
                operate(state, 'tick', drive=transport)  # persistent backoff, same day
                self.assertEqual(status(state)['pending'], 1)
                transport.fail = False
                operate(state, 'retry', drive=transport)
                self.assertEqual(status(state)['pending'], 0)
                self.assertIsNotNone(status(state)['last_uploaded_utc'])
                self.assertIsNone(status(state)['last_restored_utc'])
                operate(state, 'run', drive=transport)
            self.assertEqual(len(transport.uploads), 2)
            self.assertEqual(transport.uploads[0][1], before_digest)
            self.assertNotEqual(transport.uploads[0][0], transport.uploads[1][0])
            self.assertEqual(set(json.loads((state/'public-status.json').read_bytes())),
                             {'last_error','configured','pending','last_uploaded_utc','last_restored_utc'})
            self.assertEqual(list((state/'queue').glob('*.age')), [])


class AudioRestoreTests(unittest.TestCase):
    def test_closed_original_wav_and_monitoring_records_survive_owner_restore(self):
        from radioinspector.private_backup import configure, enqueue, restore
        from tests.archive_migration_fixture import add_current_metadata, current_metadata_values
        from tests.test_monitoring_guard import GuardTests
        GuardTests.setUp(self)
        add_current_metadata(self.sessions, self.session.id, self.session.streams[1].id)
        expected = current_metadata_values(self.sessions._store._connection)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = root/'identity'
            generate_identity(owner)
            recipient = subprocess.check_output(['age-keygen','-y',owner], text=True).strip()
            state = root/'sender'
            configure(state, self.sessions._store.path, recipient, [])
            enqueue(state)
            encrypted, = (state/'queue').glob('*.age')
            result = restore(root/'clean-machine', encrypted, owner, root/'restored')
            self.assertEqual(result['canonical']['counts']['artifacts'], 1)
            with closing(sqlite3.connect(root/'restored/recovery/archive.sqlite')) as db:
                self.assertEqual(current_metadata_values(db), expected)


class InvalidPayloadTests(unittest.TestCase):
    def test_authenticated_invalid_package_reports_integrity_and_leaves_no_restore(self):
        from radioinspector.private_backup import status
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root/'owner'
            generate_identity(key)
            recipient = subprocess.check_output(['age-keygen','-y',key], text=True).strip()
            blob = root/'unexpected.age'
            with blob.open('xb') as output:
                subprocess.run(['age','--encrypt','--recipient',recipient], input=b'not a recovery zip',
                               stdout=output, check=True)
            result = subprocess.run([sys.executable,'-m','radioinspector.private_backup','--state',root/'state',
                                    'restore','--input',blob,'--identity',key,'--output',root/'restored'],
                                    capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), {'error':'integrity'})
            self.assertEqual(result.stderr, b'')
            self.assertEqual(status(root/'state')['last_error'], 'integrity')
            self.assertIsNone(status(root/'state')['last_restored_utc'])
            self.assertFalse((root/'restored').exists())


class ScheduledTickTests(unittest.TestCase):
    def test_agent_without_shell_path_captures_with_explicit_age_and_preserves_offline_job(self):
        from radioinspector.private_backup import configure, status
        import os
        import shutil
        import sys
        age = shutil.which('age')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root/'owner'
            generate_identity(key)
            recipient = subprocess.check_output(['age-keygen','-y',key], text=True).strip()
            state = root/'private state'
            with closing(SQLiteSessionStore(str(root/'node'))) as store:
                record(store)
                configure(state, root/'node', recipient, [])
            result = subprocess.run([sys.executable,'-m','radioinspector.private_backup_schedule','tick',
                                     '--state',state,'--age',age,'--daily-at','00:00'],
                                    capture_output=True, env={**os.environ,'PATH':''})
            self.assertEqual(result.returncode, 1)  # uploader has no OAuth credentials
            self.assertNotIn(str(state).encode(), result.stderr)
            self.assertEqual(status(state)['pending'], 1)
            self.assertEqual(status(state)['last_error'], 'authorization')
            self.assertIsNone(status(state)['last_uploaded_utc'])
            ciphertext, = (state/'queue').glob('*.age')
            self.assertTrue(ciphertext.read_bytes().startswith(b'age-encryption.org/v1'))

    def test_explicit_age_executable_runs_without_any_path_search(self):
        import os
        import shutil
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = root/'owner'
            generate_identity(owner)
            recipient = subprocess.check_output(['age-keygen','-y',owner], text=True).strip()
            state = root/'state'
            with closing(SQLiteSessionStore(str(root/'node'))) as store:
                record(store)
            env = {**os.environ,'PATH':'','ORI_PRIVATE_BACKUP_AGE':shutil.which('age')}
            command = [sys.executable,'-m','radioinspector.private_backup','--state',state]
            for args in (['configure','--source',root/'node','--recipient',recipient], ['enqueue']):
                result = subprocess.run(command+args, env=env, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout)
            ciphertext, = (state/'queue').glob('*.age')
            result = subprocess.run(command+['restore','--input',ciphertext,'--identity',owner,
                                             '--output',root/'restore'], env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout)
