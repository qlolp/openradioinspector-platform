"""The resume preflight must run before any physical operation."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools import receiver_grid as grid


class ResumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.argv = ['receiver_grid', '--node', 'http://127.0.0.1:8181', '--output', str(self.root),
                     '--tiny-port', 'T', '--rf-port', 'R', '--ar-port', 'A', '--receive-path',
                     'separate-antennas', '--start-hz', '250000000', '--stop-hz', '252230000', '--resume']
        self.manifest = dict(schema=1, start_hz=250000000, stop_hz=252230000, step_hz=10000,
                             windows=2, receive_path='separate-antennas', ports=['T', 'R', 'A'],
                             captured_windows=1, runtime=None)
        self.node = Mock()
        for i in (1, 2):
            folder = self.root / f'{i:04d}'
            folder.mkdir()
            draft = dict(id=f'grid-{i}', metadata={'receive_only': True})
            grid.save(folder / 'session.json', draft)
            (folder / 'originals.ndjson').write_bytes(b'example')
        self.receipt(1)
        self.node.request.side_effect = lambda path: dict(id=path.split('/')[-1],
                                                         metadata={'receive_only': True}, state='stopped')
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.guard = stack.enter_context(patch('tools.receiver_grid_restore.guarded'))
        self.guard.return_value.__enter__.return_value = 'usb'
        self.capture = stack.enter_context(patch('tools.receiver_grid.capture'))
        stack.enter_context(patch('tools.receiver_grid.Node', return_value=self.node))

    def receipt(self, i):
        grid.save(self.root / f'{i:04d}' / 'capture.json',
                  dict(sha256=hashlib.sha256(b'example').hexdigest(), session_id=f'grid-{i}'))

    def invoke(self):
        grid.save(self.root / 'run.json', self.manifest)
        with patch('sys.argv', self.argv):
            grid.main()

    def rejected(self, reason):
        with self.assertRaisesRegex(ValueError, reason):
            self.invoke()
        self.guard.assert_not_called()
        self.capture.assert_not_called()
        self.node.export.assert_not_called()
        self.assertTrue(all(len(c.args) == 1 for c in self.node.request.call_args_list))
        self.assertFalse(list(self.root.glob('*-partial-*')))

    def test_mismatch_before_cleanup(self):
        self.manifest['ports'] = ['A', 'R', 'T']
        self.rejected('configuration')
        self.node.request.assert_not_called()

    def test_corrupt_before_cleanup(self):
        (self.root / '0001/originals.ndjson').write_bytes(b'changed')
        self.rejected('digest')
        self.node.request.assert_not_called()

    def test_other_archive(self):
        self.node.request.side_effect = lambda path: dict(id='grid-1', metadata={})
        self.rejected('different archive')

    def test_interrupted_session_must_match_before_stop(self):
        self.node.request.side_effect = lambda path: dict(id=path.split('/')[-1], state='running',
                                                         metadata={'receive_only': path.endswith('1')})
        self.rejected('different archive')

    def test_cannot_bind_empty_run_to_unknown_server(self):
        self.manifest['captured_windows'] = 0
        (self.root / '0001/session.json').unlink()
        self.rejected('Cannot verify')
        self.node.request.assert_not_called()

    def test_resume_first_window_checks_session_before_cleanup(self):
        self.manifest['captured_windows'] = 0
        self.node.request.side_effect = lambda path: dict(id='other', metadata={})
        self.rejected('different archive')

    def missing_first_session(self, runtime):
        self.manifest.update(captured_windows=0, runtime='original')
        (self.root / '0001/capture.json').unlink()
        (self.root / '0001/originals.ndjson').unlink()

        def request(path):
            if path == '/health':
                return {'runtime_instance_id': runtime}
            if path == '/sessions/grid-1':
                raise RuntimeError(f'{path} returned 404: missing')
            return dict(id='grid-2', metadata={'receive_only': True}, state='stopped')
        self.node.request.side_effect = request

    def test_resume_draft_before_first_session_created(self):
        self.missing_first_session('original')

        def simulate(node, folder, draft, timeout):
            (folder / 'originals.ndjson').write_bytes(b'new')
        self.capture.side_effect = simulate
        with patch('tools.receiver_grid.time.sleep'):
            self.invoke()
        self.assertEqual([c.args[0] for c in self.node.request.call_args_list[:2]],
                         ['/sessions/grid-1', '/health'])
        self.guard.assert_called_once()
        self.assertEqual(self.capture.call_count, 2)
        self.node.export.assert_not_called()
        self.assertEqual(json.loads((self.root / 'run.json').read_bytes())['captured_windows'], 2)

    def test_uncreated_first_session_requires_same_runtime(self):
        self.missing_first_session('different')
        self.rejected('Cannot verify')

    def test_committed_session_missing_cannot_use_runtime(self):
        self.manifest['runtime'] = 'original'
        self.node.request.side_effect = RuntimeError('/sessions/grid-1 returned 404: missing')
        with self.assertRaisesRegex(RuntimeError, 'returned 404'):
            self.invoke()
        self.node.request.assert_called_once_with('/sessions/grid-1')
        self.guard.assert_not_called()
        self.capture.assert_not_called()

    def test_server_error_is_not_a_missing_draft(self):
        self.missing_first_session('original')
        self.node.request.side_effect = RuntimeError('/sessions/grid-1 returned 503: upstream returned 404: missing')
        with self.assertRaisesRegex(RuntimeError, 'returned 503'):
            self.invoke()
        self.node.request.assert_called_once_with('/sessions/grid-1')
        self.guard.assert_not_called()
        self.capture.assert_not_called()

    def test_complete_with_pending_restore_still_runs_guard(self):
        self.receipt(2)
        self.manifest['captured_windows'] = 2
        grid.save(self.root / 'rf-profile.json', dict(port='R', restored=False))
        self.invoke()
        self.guard.assert_called_once()
        self.capture.assert_not_called()

    def test_invalid_window_count(self):
        self.manifest['captured_windows'] = True
        self.rejected('number of committed')
        self.node.request.assert_not_called()

    def test_complete_and_restored_uses_no_ports(self):
        self.receipt(2)
        self.manifest['captured_windows'] = 2
        profile = dict(profile={'usb_identity': 'usb', 'configuration_readback': 'C0'})
        grid.save(self.root / 'rf-profile.json', dict(port='R', restored=True, before=profile, after=profile))
        self.invoke()
        self.guard.assert_not_called()
        self.capture.assert_not_called()
        self.node.request.assert_called_once_with('/sessions/grid-2')

    def test_resume_keeps_first_and_interrupted_bytes(self):
        def simulate(node, folder, draft, timeout):
            self.assertEqual(folder.name, '0002')
            (folder / 'originals.ndjson').write_bytes(b'new')
        self.capture.side_effect = simulate
        self.invoke()
        self.capture.assert_called_once()
        self.assertEqual((self.root / '0001/originals.ndjson').read_bytes(), b'example')
        self.assertEqual(next(self.root.glob('0002-partial-*/originals.ndjson')).read_bytes(), b'example')
        self.assertEqual((self.root / '0002/originals.ndjson').read_bytes(), b'new')
        self.assertEqual(json.loads((self.root / 'run.json').read_bytes())['captured_windows'], 2)
