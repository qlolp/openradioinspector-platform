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
