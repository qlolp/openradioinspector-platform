import http.client
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from radioinspector.web.server import create_server


class PrivateBackupStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        environment = patch.dict(os.environ, {'ORI_PRIVATE_BACKUP_STATE': str(self.state)})
        environment.start()
        self.addCleanup(environment.stop)
        self.server = create_server(host='127.0.0.1', port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path='/api/v1/private-backup/status'):
        client = http.client.HTTPConnection(*self.server.server_address, timeout=4)
        try:
            client.request('GET', path)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_absent_status_is_unconfigured_not_a_successful_backup(self):
        code, packet = self.get()
        self.assertEqual(code, 200)
        self.assertEqual(packet['data'], dict(configured=False, pending=0,
            last_uploaded_utc=None, last_restored_utc=None, last_error=None))
        self.assertFalse((self.state / 'public-status.json').exists())

    def test_only_known_fields_and_safe_error_codes_leave_node(self):
        receipt = {'configured': True, 'pending': 2,
                   'last_uploaded_utc': '2026-11-30T21:00:00Z',
                   'last_restored_utc': None, 'last_error': 'private diagnostic',
                   'provider_response': 'private hostname and secret'}
        (self.state / 'public-status.json').write_text(json.dumps(receipt))
        code, packet = self.get()
        self.assertEqual(code, 200)
        self.assertEqual(packet['data'], {**{k: receipt[k] for k in
            ('configured', 'pending', 'last_uploaded_utc', 'last_restored_utc')}, 'last_error':'unavailable'})

    def test_corrupt_receipt_is_unavailable_and_paths_cannot_be_supplied(self):
        (self.state / 'public-status.json').write_text('private diagnostic')
        code, packet = self.get()
        self.assertEqual(code, 503)
        self.assertNotIn('private diagnostic', json.dumps(packet))
        self.assertEqual(self.get('/api/v1/private-backup/status?file=other')[0], 400)
