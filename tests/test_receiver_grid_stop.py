"""Synthetic stop receipts for the three-receiver grid. No hardware access."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from tools.receiver_grid import BINS, LOW, STEP, capture, session


class GridStopTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.receipt = self.folder / 'shutdown.json'
        high = LOW + (BINS - 1) * STEP
        self.draft = session('sample', LOW, high, ['a', 'b', 'c'], 'separate-antennas')
        self.node = Mock()
        self.node.export.return_value = dict.fromkeys(('tiny', 'rf', 'ar'), set(range(LOW, high + 1, STEP)))
        self.polls = []
        self.stopping = False
        self.closed = False
        self.node.request.side_effect = self.respond

    def respond(self, path, body=None):
        if path.endswith('/workers/stop'):
            self.stopping = True
        elif path.endswith('/stop'):
            self.closed = True
        elif path.endswith('/workers'):
            if self.stopping:
                return self.polls.pop(0)
            return [dict(stream_id=s['id'], device=s['device'], alive=s['id'] != 'sample-ar',
                         measurements=BINS) for s in self.draft['streams']]

    def run_capture(self, pending, after, elapsed):
        self.polls = [pending, after]
        with patch('tools.receiver_grid.time') as clock:
            clock.monotonic.side_effect = [0, 1, 2, 2 + elapsed]
            capture(self.node, self.folder, self.draft, 60)

    def test_timeout_records_only_pending_workers_and_still_checks_export(self):
        rows = [dict(alive=False, device='done'),
                dict(alive=True, device='RF Explorer', measurements=17, state='running',
                     stopping=True, last_error='private path', port='private port'),
                dict(alive=True, device='tinySA', measurements=8, state='running')]
        self.run_capture(rows, [], 15.25)
        self.assertEqual(json.loads(self.receipt.read_text()), {
            'graceful_timeout': True, 'elapsed_ms': 15250,
            'pending': [
                dict(device='RF Explorer', state='running', stopping=True, measurements=17, has_error=True),
                dict(device='tinySA', state='running', stopping=None, measurements=8, has_error=False)]})
        self.assertTrue(self.closed)
        self.node.export.assert_called_once()

    def test_clean_stop_needs_no_timeout_receipt(self):
        self.run_capture([dict(alive=False)], [], 0)
        self.assertFalse(self.receipt.exists())
        self.assertTrue(self.closed)
        self.node.export.assert_called_once()

    def test_still_alive_after_session_stop_blocks_export(self):
        with self.assertRaisesRegex(RuntimeError, 'active receiver'):
            self.run_capture([dict(alive=True)], [dict(alive=True)], 15)
        self.assertTrue(self.receipt.exists())
        self.assertTrue(self.closed)
        self.node.export.assert_not_called()
