"""Regression checks for the joint grid and independent host acquisition intervals."""
from datetime import datetime, timedelta, timezone
import unittest

from tools.receiver_grid import BINS, HIGH, LOW, STEP, Node, session, windows
from tools.receiver_grid_report import Reading, window_rows


class ReceiverGridTests(unittest.TestCase):
    def test_actual_grid_keeps_both_edges_and_only_the_final_overlap(self):
        plan = windows()
        grid = [hz for low, high in plan for hz in range(low, high + 1, STEP)]
        self.assertEqual((len(plan), len(grid), len(set(grid))), (701, 701 * BINS, 78501))
        self.assertEqual((min(grid), max(grid)), (LOW, HIGH))
        self.assertEqual(set(grid), set(range(LOW, HIGH + 1, STEP)))
        self.assertEqual(len(windows(LOW, LOW + 111 * STEP)), 1)
        for bad in ((LOW, LOW+STEP), (LOW+1, HIGH), (LOW, HIGH+STEP)):
            with self.assertRaises(ValueError):
                windows(*bad)

    def test_session_is_passive_and_keeps_the_receiver_in_native_units(self):
        draft = session('x', LOW, LOW + 111*STEP, ['t','f','a'], 'separate-antennas')
        self.assertTrue(draft['metadata']['receive_only'])
        t,f,a = draft['streams']
        self.assertEqual([x['level_unit'] for x in (t,f,a)], ['dBm','dBm','s_meter_count'])
        self.assertEqual(a['settings']['fast_scan']['step_hz'], STEP)
        self.assertEqual(f['settings']['detector'], 'normal')
        with self.assertRaises(ValueError):
            Node('http://127.0.0.1.example.com')

    def test_each_point_links_real_bins_and_discloses_missing_and_disjoint_times(self):
        at = datetime(2026,1,1,tzinfo=timezone.utc)
        def read(role, name, start, end):
            begin, finish = at+timedelta(milliseconds=start), at+timedelta(milliseconds=end)
            raw=dict(id=name,stream_id=role, interval=dict(started_at=begin.isoformat(), ended_at=finish.isoformat()))
            if role == 'ar':
                raw.update(frequency_hz=LOW, level=12, level_unit='s_meter_count')
            else:
                raw.update(levels=[-70,-80], level_unit='dBm')
            return Reading(raw,begin,finish)
        sources={'tiny':[read('tiny','old',0,1),read('tiny','new',3,5)],
                 'rf':[read('rf','f',3,4)], 'ar':[read('ar','a',4,5)]}
        first, last = window_rows(sources,[LOW, LOW+STEP])
        self.assertEqual(first['sources']['tiny']['id'],'new')
        self.assertEqual(first['sources']['ar']['level'],12)
        self.assertEqual(first['gap_ms'],0)
        self.assertEqual(last['sources']['tiny']['bin_index'],1)
        self.assertNotIn('ar',last['sources'])
        self.assertIsNone(last['gap_ms'])
        sources['ar']=[read('ar','a',8,9)]
        self.assertEqual(next(window_rows(sources,[LOW]))['gap_ms'],4)

    def test_recover_after_partial_export_without_overwriting_failed_bytes(self):
        import io
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class Response(io.BytesIO):
            headers = {'X-Archive-Sweeps': '0', 'X-Archive-Observations': '0'}

        header = dict(format='openradioinspector-archive-ndjson', format_version=1, session_id='s')
        node = Node('http://127.0.0.1:9000')
        node.open = lambda *a, **k: Response(json.dumps(header).encode() + b'\n')
        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / 'originals.ndjson'
            previous = dest.with_suffix('.partial')
            previous.write_bytes(b'interrupted')
            node.export('/sessions/s', 's', dest)
            self.assertEqual(json.loads(dest.read_bytes()), header)
            self.assertEqual(previous.read_bytes(), b'interrupted')

    def test_comparison_allows_one_observed_change_and_keeps_scales_separate(self):
        from copy import deepcopy
        from unittest.mock import patch
        from tools.receiver_grid_compare import compare

        bounds = (LOW, LOW + 111 * STEP)
        config = {'ar': {'port': 'COM5'}}
        before = dict(session_id='before', sha256='a', receive_path='separate-antennas',
                      tiny_rbw_requested_hz=10_000,
                      analyzers={'tiny': {'median_dbm': -70}, 'rf': {'median_dbm': -80}})
        after = deepcopy(before)
        after.update(session_id='after', sha256='b', tiny_rbw_requested_hz=30_000)
        after['analyzers']['tiny']['median_dbm'] += 4

        def run():
            samples = [{bounds: (config, item)} for item in (before, after)]
            with patch('tools.receiver_grid_compare.frequency_sample', side_effect=samples):
                return compare('first', 'second', LOW)
        result = run()
        self.assertEqual(result['changed'], ['tiny_rbw_requested_hz'])
        self.assertEqual(result['within_analyzer_delta_db'], {'tiny': 4, 'rf': 0})
        self.assertEqual(result['origin'], 'undetermined')
        after['receive_path'] = '50-ohm-loads'
        with self.assertRaisesRegex(ValueError, 'one declared variable'):
            run()

    def test_shift_compares_one_actual_frequency_at_different_bin_indices(self):
        from unittest.mock import patch
        from tools.receiver_grid_compare import compare

        first = (LOW, LOW + 111 * STEP)
        second = (LOW + STEP, LOW + 112 * STEP)
        settings = {'same': True}
        def sample(name):
            return dict(sha256=name, session_id=name, tiny_rbw_requested_hz=10_000,
                        receive_path='separate-antennas', analyzers={role: {'median_dbm': -80} for role in ('tiny','rf')})
        def run(allow):
            with patch('tools.receiver_grid_compare.frequency_sample', side_effect=[
                    {first: (settings, sample('a'))}, {second: (settings, sample('b'))}]):
                return compare('a', 'b', LOW + STEP, allow)
        with self.assertRaisesRegex(ValueError, 'completed window'):
            run(False)
        result = run(True)
        self.assertEqual(result['changed'], ['window_position'])
        self.assertEqual((result['first_window_hz'], result['repeat_window_hz']), (first, second))

    def test_focus_respects_exclusive_stop_at_upper_edge(self):
        from tools.receiver_grid_focus import detail_operation
        for hz in (LOW, HIGH-STEP, 114_600_000):
            kind, p = detail_operation(hz)
            self.assertEqual(kind, 'acquire.raw')
            self.assertTrue(LOW <= p['start_hz'] <= hz < p['stop_hz'] <= HIGH)
        self.assertEqual(detail_operation(HIGH), ('acquire.zero', {'start_hz': HIGH, 'points': 100}))
        with self.assertRaises(ValueError):
            detail_operation(LOW+1)

    def test_archive_acceptance_distinguishes_duplicate_rx_from_full_grid(self):
        import io
        import json
        import tempfile
        from pathlib import Path

        header = dict(format='openradioinspector-archive-ndjson', format_version=1, session_id='s')
        grid = [LOW, LOW + STEP]
        sweep = dict(session_id='s', level_unit='dBm', levels=[-70, -80], frequencies_hz=grid,
                     settings={'simulated': False})
        point = dict(session_id='s', stream_id='s-ar', frequency_hz=LOW, level_unit='s_meter_count',
                     metadata={'simulated': False, 'observed_frequency_hz': LOW})
        entries = [dict(kind='sweep', measurement=dict(sweep, stream_id='s-'+role)) for role in ('tiny','rf')]
        entries += [dict(kind='observation', measurement=point)] * 2
        class Response(io.BytesIO):
            headers = {'X-Archive-Sweeps':'2', 'X-Archive-Observations':'2'}
        raw = b''.join(json.dumps(v).encode() + b'\n' for v in [header, *entries])
        node = Node('http://127.0.0.1')
        node.open = lambda *args, **kwargs: Response(raw)
        with tempfile.TemporaryDirectory() as directory:
            seen = node.export('/sessions/s', 's', Path(directory) / 'raw.ndjson', grid)
        self.assertEqual(seen, {'s-tiny':set(grid), 's-rf':set(grid), 's-ar':{LOW}})

    def test_recover_refuses_a_different_session_before_making_changes(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from tools.receiver_grid_focus import recover
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            meta = {'receiver_focus': {'frequency_hz':LOW, 'original_session_id':'original'}}
            (folder / 'session.json').write_text(json.dumps({'id':'focus-example','metadata':meta}))
            (folder / 'focus.json').write_text(json.dumps({'frequency_hz':LOW,'original':{'session_id':'original'}}))
            node = Mock()
            node.request.return_value = {'id':'focus-example','metadata':{}}
            with self.assertRaisesRegex(ValueError, 'archive differs'):
                recover(node, folder)
            node.request.assert_called_once_with('/sessions/focus-example')
            node.export.assert_not_called()

    def test_focus_failure_restores_both_instruments_and_closes_only_owned_session(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from tools.receiver_grid_focus import focus

        with TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            (run / '0001').mkdir(parents=True)
            output = Path(tmp) / 'result'
            bounds = (LOW, LOW + 111*STEP)
            draft = session('old', *bounds, ['t','r','a'], 'separate-antennas')
            (run / '0001' / 'session.json').write_text(json.dumps(draft))
            (run / 'run.json').write_text(json.dumps(dict(start_hz=bounds[0], stop_hz=bounds[1])))
            target = dict(window=1, session_id='old', receive_path='separate-antennas', tiny_rbw_requested_hz=10_000)
            node = Mock()
            node.request.side_effect = lambda path, data=None: [] if path.endswith('/workers') else {}
            n = 0
            def original(*args):
                nonlocal n
                n += 1
                t = f'2026-12-04T18:00:{n:02d}Z'
                return dict(id=str(n), frequencies_hz=list(bounds), interval=dict(started_at=t,ended_at=t))
            with patch('tools.receiver_grid_focus.frequency_sample',return_value={bounds:({},target)}), \
                 patch('tools.receiver_grid_focus.latest',side_effect=original), \
                 patch('tools.receiver_grid_focus.narrow',side_effect=TimeoutError('detail failed')):
                with self.assertRaisesRegex(TimeoutError, 'detail failed'):
                    focus(node, run, output, LOW+STEP)
            receipt = json.loads((output/'focus.json').read_bytes())
            self.assertTrue(receipt['restored'])
            self.assertFalse(receipt['restore_required'])
            saved = json.loads((output/'session.json').read_bytes())
            sid = saved['id']
            path = '/sessions/' + sid
            calls = [c.args for c in node.request.call_args_list]
            tunes = [data['frequency_hz'] for route,data in (c for c in calls if len(c)==2) if route.endswith('/tune')]
            self.assertEqual(tunes, [LOW+STEP, LOW])
            self.assertIn((path+'/streams/'+sid+'-tiny/stop', {'mode':'graceful'}), calls)
            self.assertNotIn((path+'/streams/'+sid+'-rf/stop', {}), calls)
            node.export.assert_called_once_with(path,sid,output/'originals.ndjson')
