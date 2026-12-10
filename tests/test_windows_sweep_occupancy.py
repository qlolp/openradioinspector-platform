"""Synthetic core/client parity, frozen requests and lossless local exports."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch
from radioinspector.observation_conclusion import build_conclusion
from radioinspector.sweep_intercept import summarize_intercept
from radioinspector.sweep_occupancy import summarize_occupancy
from radioinspector.windows.client import AverageChangeResult, PlatformClient
from radioinspector.windows.observation_conclusion import (
    conclusion_text, save_conclusion_file, validate_conclusion,
)
from radioinspector.windows.session_journal import (
    journal_text, save_journal_file, validate_journal,
)
from radioinspector.windows.sweep_intercept import (
    intercept_text, parse_durations_text, save_intercept_file, validate_intercept,
)
from radioinspector.windows.sweep_occupancy import validate_occupancy, save_occupancy_file, occupancy_text
from tests.test_windows_sweep_context import panel

FIXTURE = Path(__file__).parent / 'fixtures/sweep-occupancy-v1.json'


def result():
    return json.loads(FIXTURE.read_text())['data']


def source(data):
    return dict(data['items'][2], session_id=data['session_id'], stream_id=data['stream_id'], frequencies_hz=data['frequencies_hz'])


def loaded_panel():
    p = panel(); p.threshold = Mock(); p.threshold.get.return_value = '-97'
    p.exporting = False; p.occupancy_button = Mock(); p.export_button = Mock()
    data = result(); p.app.snapshot.sweeps = [source(data)]
    p.analyze(True)
    p.future.set_result(AverageChangeResult(data, json.dumps(data, ensure_ascii=False)))
    p.finish(p.generation)
    return p


class OccupancyClientTests(unittest.TestCase):
    def test_golden_matches_core_and_preserves_all_bins(self):
        data = result()
        self.assertEqual(data['occupancy'], summarize_occupancy(data, -97))
        self.assertIs(validate_occupancy(data, ('session', 's'), source(data), 2, 2, -97), data)
        self.assertIn('2/5', occupancy_text(data))
        self.assertIn('[2] 102 Гц', occupancy_text(data))

    def test_malformed_summary_is_rejected(self):
        for key, values in {
            'method': ['rf_time'], 'comparison': ['greater_or_equal'], 'threshold_dbm': [-96, True],
            'sample_count': [True, 0, 4], 'exceedance_counts': [[True]*3, [6]*3, [2]],
            'sample_fractions': [[float('nan')]*3, [0]*3], 'rf_time_occupancy': [0],
            'acquisition_span_seconds': [-1, float('inf')], 'acquisition_covered_seconds': [9],
            'acquisition_gap_seconds': [0], 'acquisition_gap_count': [True, 5],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    data = result(); data['occupancy'][key] = value
                    validate_occupancy(data, ('session','s'), source(data), 2, 2, -97)

    def test_request_validation_and_exact_endpoint(self):
        client = PlatformClient('http://localhost:8080')
        with patch.object(client, '_request', return_value={}) as request:
            client.sweep_occupancy('a/b', 'sweep-3', 2, 2, -97)
            self.assertEqual(request.call_args.args[:2], ('POST', '/sessions/a%2Fb/sweep-occupancy'))
            self.assertTrue(request.call_args.kwargs['preserve_data_json'])
            for value in (True, None, float('nan'), float('inf'), 10**400):
                with self.assertRaises(ValueError): client.sweep_occupancy('a', 'b', 2, 2, value)
            self.assertEqual(request.call_count, 1)

    def test_singleflight_and_frozen_result_clear(self):
        p = loaded_panel()
        self.assertEqual(p.data['occupancy']['exceedance_counts'], [2,2,2])
        p.executor.submit.assert_called_once_with(p.app.client.sweep_occupancy, 'session', 'sweep-3', 2, 2, -97)
        self.assertIsNotNone(p.result_json)
        p.app.snapshot.sweeps = []; p.update()
        self.assertIsNotNone(p.data)
        p.clear(); self.assertIsNone(p.result_json); self.assertIsNone(p.data)
        p.export_button.configure.assert_called_with(state='disabled')

    def test_export_lossless_atomic_no_clobber(self):
        data = result(); raw = json.dumps(data, ensure_ascii=False)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'result.json'
            save_occupancy_file(path, data, raw)
            text = path.read_text(); self.assertIn('9007199254740993', text)
            self.assertIn(raw, text)
            self.assertEqual(json.loads(text)['data'], data)
            with self.assertRaises(FileExistsError): save_occupancy_file(path, data, raw)
            self.assertEqual(path.read_text(), text)
            self.assertEqual(list(Path(directory).iterdir()), [path])
            with self.assertRaises(ValueError): save_occupancy_file(path, data, '{}', True)

    def test_export_dialog_cancel_and_stale_generation(self):
        for action in ('cancel', 'clear', 'disconnect', 'close'):
            p = loaded_panel()
            def choose(**kwargs):
                if action != 'cancel': getattr(p, action)()
                return '' if action == 'cancel' else '/tmp/should-never-be-written.json'
            with patch('tkinter.filedialog.asksaveasfilename', side_effect=choose), patch('radioinspector.windows.sweep_occupancy.save_occupancy_file') as save:
                p.export_result(); save.assert_not_called()
                self.assertFalse(p.exporting)

    def test_panel_exports_transport_result_without_reencoding(self):
        p = loaded_panel()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'result.json'
            with patch('tkinter.filedialog.asksaveasfilename', return_value=str(path)):
                p.export_result()
            self.assertEqual(json.loads(path.read_text())['data'], dict(p.data))
            self.assertIn(p.result_json, path.read_text())


def intercept_result(durations=(0.125, 1.0, 5.0)):
    data = result()
    data.pop('occupancy', None)
    ordered = sorted(float(x) for x in durations)
    data['durations_seconds'] = ordered
    data['intercept'] = summarize_intercept(data, ordered)
    return data


def loaded_intercept_panel():
    p = panel(); p.durations = Mock(); p.durations.get.return_value = '5, 0.125, 1'
    p.exporting = False; p.occupancy_button = Mock(); p.intercept_button = Mock(); p.export_button = Mock()
    data = intercept_result(); p.app.snapshot.sweeps = [source(data)]
    p.analyze_intercept()
    raw_json = FIXTURE.read_text()
    # Preserve large 64-bit integer settings token 9007199254740993 in wire JSON
    raw_data_obj = json.loads(raw_json)['data']
    raw_data_obj.pop('occupancy', None)
    raw_data_obj['durations_seconds'] = data['durations_seconds']
    raw_data_obj['intercept'] = data['intercept']
    wire = json.dumps(raw_data_obj, ensure_ascii=False).replace('9007199254740992', '9007199254740993')
    p.future.set_result(AverageChangeResult(data, wire))
    p.finish(p.generation)
    return p


class InterceptClientTests(unittest.TestCase):
    def test_golden_matches_core_and_validates_strictly(self):
        self.assertEqual(parse_durations_text('5, 0.125, 1'), [0.125, 1.0, 5.0])
        for bad in ('', '0', '-1', '86401', '1, 1', 'abc', ','.join(str(i) for i in range(1, 18))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_durations_text(bad)
        data = intercept_result()
        self.assertIs(validate_intercept(data, ('session', 's'), source(data), 2, 2, [5.0, 0.125, 1.0]), data)
        text = intercept_text(data)
        self.assertIn('циклов N=4', text)
        self.assertIn('Вероятность обнаружения: unknown', text)
        self.assertIn('τ = 0.125 с', text)

    def test_malformed_intercept_summary_is_rejected(self):
        for key, values in {
            'method': ['sample_fraction'],
            'durations_seconds': [[0.125, 1.0]],
            'cycle_count': [True, 3],
            'detection_probability': [0.5, 0],
            'cycle_time_seconds': [-1, float('inf')],
            'covered_time_seconds': [999.0],
            'covered_fraction': [1.5, None],
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    data = intercept_result()
                    data['intercept'][key] = value
                    validate_intercept(data, ('session', 's'), source(data), 2, 2, [0.125, 1.0, 5.0])

    def test_client_endpoint_and_panel_lossless_export(self):
        client = PlatformClient('http://localhost:8080')
        with patch.object(client, '_request', return_value={}) as request:
            client.sweep_intercept('a/b', 'sweep-3', 2, 2, [5.0, 0.125, 1.0])
            self.assertEqual(request.call_args.args[:2], ('POST', '/sessions/a%2Fb/sweep-intercept'))
            self.assertEqual(request.call_args.args[2]['durations_seconds'], [0.125, 1.0, 5.0])
            self.assertTrue(request.call_args.kwargs['preserve_data_json'])
            for bad in ([], [0], [True], [1.0, 1.0], [float('nan')]):
                with self.assertRaises(ValueError):
                    client.sweep_intercept('a', 'b', 2, 2, bad)
        p = loaded_intercept_panel()
        p.executor.submit.assert_called_once_with(
            p.app.client.sweep_intercept, 'session', 'sweep-3', 2, 2, [0.125, 1.0, 5.0]
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sweep-intercept.json'
            with patch('tkinter.filedialog.asksaveasfilename', return_value=str(path)) as dialog:
                p.export_result()
            self.assertEqual(dialog.call_args.kwargs['initialfile'], 'sweep-intercept.json')
            saved = path.read_text(encoding='utf-8')
            self.assertIn('9007199254740993', saved)
            parsed = json.loads(saved)
            self.assertEqual(parsed['format'], 'openradioinspector-sweep-intercept')
            self.assertEqual(parsed['format_version'], 1)
            self.assertIsNone(parsed['data']['intercept']['detection_probability'])


def conclusion_result(durations=(0.125, 1.0, 5.0), threshold_dbm=-97.0):
    window = intercept_result(durations)
    return {
        'window': window,
        'threshold_dbm': threshold_dbm,
        'conclusion': build_conclusion(window, threshold_dbm),
    }


def loaded_conclusion_panel(threshold_text='-97'):
    p = panel()
    p.durations = Mock(); p.durations.get.return_value = '5, 0.125, 1'
    p.threshold = Mock(); p.threshold.get.return_value = threshold_text
    p.exporting = False
    p.occupancy_button = Mock(); p.intercept_button = Mock(); p.conclusion_button = Mock(); p.export_button = Mock()
    thr = None if not threshold_text.strip() else float(threshold_text)
    data = conclusion_result(threshold_dbm=thr)
    p.app.snapshot.sweeps = [source(data['window'])]
    p.analyze_conclusion()
    raw_window = json.loads(FIXTURE.read_text())['data']
    raw_window.pop('occupancy', None)
    raw_window['durations_seconds'] = data['window']['durations_seconds']
    raw_window['intercept'] = data['window']['intercept']
    raw_obj = {'window': raw_window, 'threshold_dbm': thr, 'conclusion': data['conclusion']}
    wire = json.dumps(raw_obj, ensure_ascii=False).replace('9007199254740992', '9007199254740993')
    p.future.set_result(AverageChangeResult(data, wire))
    p.finish(p.generation)
    return p


class ConclusionClientTests(unittest.TestCase):
    def test_golden_matches_core_and_validates_with_and_without_threshold(self):
        for thr in (-97.0, None):
            data = conclusion_result(threshold_dbm=thr)
            self.assertIs(
                validate_conclusion(data, ('session', 's'), source(data['window']), 2, 2, [5.0, 0.125, 1.0], thr),
                data,
            )
            text = conclusion_text(data)
            self.assertIn('Не обнаружено', text)

    def test_malformed_conclusion_is_rejected(self):
        for mutator in (
            lambda d: d['conclusion'].update(method='wrong'),
            lambda d: d['conclusion'].update(detection_probability=0.5),
            lambda d: d['conclusion'].update(not_established=[
                e for e in d['conclusion']['not_established'] if e['code'] != 'absence'
            ]),
            lambda d: d.update(threshold_dbm=-90.0),
        ):
            data = conclusion_result()
            mutator(data)
            with self.assertRaises(ValueError):
                validate_conclusion(data, ('session', 's'), source(data['window']), 2, 2, [0.125, 1.0, 5.0], -97.0)

    def test_client_endpoint_and_panel_lossless_export(self):
        client = PlatformClient('http://localhost:8080')
        with patch.object(client, '_request', return_value={}) as request:
            client.observation_conclusion('a/b', 'sweep-3', 2, 2, [5.0, 0.125, 1.0], threshold_dbm=-97)
            self.assertEqual(request.call_args.args[:2], ('POST', '/sessions/a%2Fb/observation-conclusion'))
            self.assertEqual(request.call_args.args[2]['durations_seconds'], [0.125, 1.0, 5.0])
            self.assertEqual(request.call_args.args[2]['threshold_dbm'], -97.0)
            self.assertTrue(request.call_args.kwargs['preserve_data_json'])
            client.observation_conclusion('a/b', 'sweep-3', 2, 2, [0.5], threshold_dbm=None)
            self.assertIsNone(request.call_args.args[2]['threshold_dbm'])
            for bad_thr in (True, 'bad', float('nan'), float('inf')):
                with self.assertRaises(ValueError):
                    client.observation_conclusion('a', 'b', 2, 2, [0.5], threshold_dbm=bad_thr)

        for threshold_text, expected_thr in (('-97', -97.0), ('', None)):
            p = loaded_conclusion_panel(threshold_text)
            p.executor.submit.assert_called_once_with(
                p.app.client.observation_conclusion, 'session', 'sweep-3', 2, 2, [0.125, 1.0, 5.0], expected_thr
            )
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'observation-conclusion.json'
                with patch('tkinter.filedialog.asksaveasfilename', return_value=str(path)) as dialog:
                    p.export_result()
                self.assertEqual(dialog.call_args.kwargs['initialfile'], 'observation-conclusion.json')
                saved = path.read_text(encoding='utf-8')
                self.assertIn('9007199254740993', saved)
                parsed = json.loads(saved)
                self.assertEqual(parsed['format'], 'openradioinspector-observation-conclusion')
                self.assertEqual(parsed['format_version'], 1)
                self.assertEqual(parsed['data']['threshold_dbm'], expected_thr)
                self.assertIsNone(parsed['data']['conclusion']['detection_probability'])


def journal_result(max_gap=None):
    source_obj = {
        'session_id': 'session',
        'stream_id': 's',
        'from': None,
        'until': None,
        'boundary': 4,
        'sweeps_boundary': 2,
        'sweeps': 2,
        'events': 4,
        'record_sha256': 'a' * 64,
        'journal_sha256': 'b' * 64,
    }
    threshold = 2.5 if max_gap is not None else 3.0
    journal = {
        'method': 'archive_session_journal',
        'source': deepcopy(source_obj),
        'conditions': {
            'session_id': 'session',
            'stream_id': 's',
            'from': None,
            'until': None,
            'started_at': '2026-12-07T08:00:00Z',
            'ended_at': '2026-12-07T08:00:01.500000Z',
            'duration_seconds': 1.5,
            'before_seconds': None,
            'after_seconds': None,
            'sweeps': 2,
            'boundary': 4,
            'sweeps_boundary': 2,
            'median_cycle_seconds': 1.0,
            'break_threshold_seconds': threshold,
            'threshold_from': 'option' if max_gap is not None else 'median_cycle',
            'events': 4,
            'listed_events': 2,
        },
        'events': [
            {'sequence': 1, 'event_type': 'session.created', 'occurred_at': '2026-12-07T08:00:00Z'},
            {'sequence': 2, 'event_type': 'session.started', 'occurred_at': '2026-12-07T08:00:00Z'},
        ],
        'counts': {'session.created': 1, 'session.started': 1, 'sweep.received': 2},
        'breaks': {'count': 0, 'total_seconds': 0.0, 'largest': [], 'share': 0.0},
        'not_established': [
            {'code': 'selection', 'text': 'Журнал относится к событиям и свипам, записанным в архив к моменту чтения.'},
            {'code': 'ether', 'text': 'Журнал описывает запись, а не эфир.'},
        ],
    }
    return {'source': source_obj, 'max_gap_seconds': max_gap, 'journal': journal}


class SessionJournalClientTests(unittest.TestCase):
    def test_validation_rendering_and_tamper_rejection(self):
        for gap in (None, 2.5):
            data = journal_result(gap)
            self.assertIs(validate_journal(data, ('session', 's'), max_gap_seconds=gap), data)
            rendered = journal_text(data)
            self.assertIn('Журнал сеанса по архиву', rendered)
            self.assertIn('a' * 64, rendered)

        for mutator in (
            lambda d: d['journal'].update(method='wrong'),
            lambda d: d['source'].update(record_sha256='z' * 64),
            lambda d: d['journal'].update(not_established=[
                e for e in d['journal']['not_established'] if e['code'] != 'ether'
            ]),
            lambda d: d.update(max_gap_seconds=5.0),
        ):
            data = journal_result(2.5)
            mutator(data)
            with self.assertRaises(ValueError):
                validate_journal(data, ('session', 's'), max_gap_seconds=2.5)

    def test_client_endpoint_and_panel_lossless_export(self):
        client = PlatformClient('http://localhost:8080')
        with patch.object(client, '_request', return_value={}) as request:
            client.session_journal('a/b', stream_id='s-1', max_gap_seconds=2.5)
            self.assertEqual(request.call_args.args[:2], ('POST', '/sessions/a%2Fb/session-journal'))
            self.assertEqual(request.call_args.args[2]['stream_id'], 's-1')
            self.assertEqual(request.call_args.args[2]['max_gap_seconds'], 2.5)
            self.assertTrue(request.call_args.kwargs['preserve_data_json'])
            for bad_gap in (True, 'bad', 0, -1.0, float('nan')):
                with self.assertRaises(ValueError):
                    client.session_journal('a', max_gap_seconds=bad_gap)

        for gap_text, expected_gap in (('', None), ('2.5', 2.5)):
            p = panel()
            p.exporting = False; p.journal_button = Mock(); p.export_button = Mock()
            p.journal_from = Mock(); p.journal_from.get.return_value = ''
            p.journal_until = Mock(); p.journal_until.get.return_value = ''
            p.journal_gap = Mock(); p.journal_gap.get.return_value = gap_text
            p.analyze_journal()
            p.executor.submit.assert_called_once_with(
                p.app.client.session_journal, 'session',
                's', None, None, expected_gap,
            )
            payload = journal_result(expected_gap)
            raw_json = json.dumps(payload, ensure_ascii=False)
            p.future.set_result(AverageChangeResult(payload, raw_json))
            p.finish(p.generation)
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'session-journal.json'
                with patch('tkinter.filedialog.asksaveasfilename', return_value=str(path)) as dialog:
                    p.export_result()
                self.assertEqual(dialog.call_args.kwargs['initialfile'], 'session-journal.json')
                parsed = json.loads(path.read_text(encoding='utf-8'))
                self.assertEqual(parsed['format'], 'openradioinspector-session-journal')
                self.assertEqual(parsed['format_version'], 1)
                self.assertEqual(parsed['data']['max_gap_seconds'], expected_gap)
                self.assertEqual(parsed['data']['journal']['method'], 'archive_session_journal')


def period_result(threshold=-80.0, durations=(0.5, 2.0)):
    from radioinspector.windows.period_conclusion import period_text, validate_period  # noqa: F401
    durs = sorted(float(d) for d in durations)
    source_obj = {
        'session_id': 'session',
        'stream_id': 's',
        'from': None,
        'until': None,
        'boundary': 3,
        'sweeps': 3,
        'record_sha256': 'c' * 64,
    }
    run_obj = {
        'started_at': '2026-12-07T08:00:00Z',
        'ended_at': '2026-12-07T08:00:02.500000Z',
        'duration_seconds': 2.5,
        'first_sweep_id': 'sweep-0',
        'last_sweep_id': 'sweep-2',
        'min_hz': 100_000_000,
        'max_hz': 100_200_000,
        'points': 3,
        'sweeps': 3,
        'settings_variants': 1,
        'registered': {
            'threshold_dbm': threshold,
            'comparison': 'strictly_greater',
            'exceeding_samples': 1,
            'sample_count': 3,
            'bins_with_exceedance': 1,
            'bins': 3,
            'exceedance_counts': [0, 1, 0],
            'top_bins': [{'offset': 1, 'frequency_hz': 100_100_000, 'exceeding': 1, 'samples': 3}],
        },
        'peak': {'level': -70.0, 'frequency_hz': 100_100_000, 'offset': 1, 'sweep_id': 'sweep-1'},
        'timing': {
            'cycle_count': 2,
            'bounds': [{'seconds': d, 'at_least': 0.5, 'sequential': 1.0, 'at_most': 1.0} for d in durs],
            'shortest_covering_seconds': 1.5,
            'blind_median_seconds': 0.5,
            'blind_max_seconds': 0.5,
        },
        'period_share': 1.0,
    }
    conclusion = {
        'method': 'archive_period_observation_conclusion',
        'source': dict(source_obj),
        'conditions': {
            'session_id': 'session',
            'stream_id': 's',
            'from': None,
            'until': None,
            'started_at': '2026-12-07T08:00:00Z',
            'ended_at': '2026-12-07T08:00:02.500000Z',
            'duration_seconds': 2.5,
            'before_seconds': None,
            'after_seconds': None,
            'sweeps': 3,
            'runs': 1,
            'boundary': 3,
        },
        'runs': [run_obj],
        'registered': {
            'threshold_dbm': threshold,
            'comparison': 'strictly_greater',
            'exceeding_samples': 1,
            'samples': 9,
            'runs_with_exceedance': 1,
        },
        'peak': {'level': -70.0, 'frequency_hz': 100_100_000, 'offset': 1, 'sweep_id': 'sweep-1', 'run': 1},
        'between_sweeps': {'count': 2, 'total_seconds': 1.0, 'largest': []},
        'durations_seconds': durs,
        'detection_probability': None,
        'not_established': [
            {'code': 'selection', 'text': 'Заключение относится к свипам, записанным в архив к моменту чтения.'},
            {'code': 'absence', 'text': '«Не обнаружено» не означает «отсутствует».'},
            {'code': 'probability', 'text': 'Вероятность обнаружения не оценивалась.'},
            {'code': 'missed_transmitter', 'text': 'Активный передатчик мог остаться незамеченным.'},
            {'code': 'one_frequency', 'text': 'Оценки даны для одной частоты сетки.'},
            {'code': 'identification', 'text': 'Превышение порога — не опознание источника.'},
        ],
    }
    return {
        'source': source_obj,
        'threshold_dbm': threshold,
        'durations_seconds': durs,
        'conclusion': conclusion,
    }


class PeriodConclusionClientTests(unittest.TestCase):
    def test_validation_rendering_and_tamper_rejection(self):
        from radioinspector.windows.period_conclusion import period_text, validate_period
        data = period_result(-80.0, [0.5, 2.0])
        self.assertIs(
            validate_period(data, ('session', 's'), threshold_dbm=-80.0, durations_seconds=[0.5, 2.0]),
            data,
        )
        rendered = period_text(data)
        self.assertIn('Заключение за период по архиву сеанса', rendered)
        self.assertIn('c' * 64, rendered)

        for mutator in (
            lambda d: d['conclusion'].update(detection_probability=0.5),
            lambda d: d['source'].update(record_sha256='z' * 64),
            lambda d: d['conclusion'].update(not_established=[
                e for e in d['conclusion']['not_established'] if e['code'] != 'absence'
            ]),
            lambda d: d.update(threshold_dbm=-60.0),
        ):
            bad = period_result(-80.0, [0.5, 2.0])
            mutator(bad)
            with self.assertRaises(ValueError):
                validate_period(bad, ('session', 's'), threshold_dbm=-80.0, durations_seconds=[0.5, 2.0])

    def test_client_endpoint_and_panel_lossless_export(self):
        client = PlatformClient('http://localhost:8080')
        with patch.object(client, '_request', return_value={}) as request:
            client.period_conclusion('a/b', -80.0, [2.0, 0.5], stream_id='s-1')
            self.assertEqual(request.call_args.args[:2], ('POST', '/sessions/a%2Fb/period-conclusion'))
            self.assertEqual(request.call_args.args[2]['threshold_dbm'], -80.0)
            self.assertEqual(request.call_args.args[2]['durations_seconds'], [0.5, 2.0])
            self.assertTrue(request.call_args.kwargs['preserve_data_json'])

        p = panel()
        p.exporting = False; p.journal_button = Mock(); p.period_button = Mock(); p.export_button = Mock()
        p.threshold = Mock(); p.threshold.get.return_value = '-80'
        p.durations = Mock(); p.durations.get.return_value = '2, 0.5'
        p.journal_from = Mock(); p.journal_from.get.return_value = ''
        p.journal_until = Mock(); p.journal_until.get.return_value = ''
        p.analyze_period()
        p.executor.submit.assert_called_once_with(
            p.app.client.period_conclusion, 'session',
            -80.0, [0.5, 2.0], 's', None, None,
        )
        payload = period_result(-80.0, [0.5, 2.0])
        raw_json = json.dumps(payload, ensure_ascii=False)
        p.future.set_result(AverageChangeResult(payload, raw_json))
        p.finish(p.generation)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'period-conclusion.json'
            with patch('tkinter.filedialog.asksaveasfilename', return_value=str(path)) as dialog:
                p.export_result()
            self.assertEqual(dialog.call_args.kwargs['initialfile'], 'period-conclusion.json')
            parsed = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(parsed['format'], 'openradioinspector-period-conclusion')
            self.assertEqual(parsed['format_version'], 1)
            self.assertEqual(parsed['data']['threshold_dbm'], -80.0)
            self.assertEqual(parsed['data']['conclusion']['method'], 'archive_period_observation_conclusion')


def dossier_result(frequency=100_000_000, threshold=-60.0, max_gap=None):
    source_obj = {
        'session_id': 'session',
        'stream_id': 's',
        'from': None,
        'until': None,
        'boundary': 3,
        'sweeps': 3,
        'frequency_hz': frequency,
        'record_sha256': 'd' * 64,
    }
    dossier = {
        'method': 'archive_candidate_dossier',
        'source': dict(source_obj),
        'conditions': {
            'session_id': 'session',
            'stream_id': 's',
            'from': None,
            'until': None,
            'started_at': '2026-12-07T08:00:00Z',
            'ended_at': '2026-12-07T08:00:02.500000Z',
            'duration_seconds': 2.5,
            'before_seconds': None,
            'after_seconds': None,
            'sweeps': 3,
            'boundary': 3,
            'frequency_hz': frequency,
            'threshold_dbm': threshold,
            'comparison': 'strictly_greater',
            'median_cycle_seconds': 1.0,
            'break_threshold_seconds': max_gap if max_gap is not None else 3.0,
            'threshold_from': 'option' if max_gap is not None else 'median_cycle',
            'covering_sweeps': 3,
            'settings_variants': 1,
            'breaks': 0,
        },
        'levels': {
            'exceeding_sweeps': 2,
            'min': -55.0,
            'median': -50.0,
            'max': -45.0,
            'max_sweep_id': 'sweep-1',
        },
        'episodes': {
            'count': 1,
            'total_seconds': 1.5,
            'single_sweep': 0,
            'kept': 1,
            'share': 0.6,
            'list': [{
                'from': '2026-12-07T08:00:00Z',
                'until': '2026-12-07T08:00:01.500000Z',
                'seconds': 1.5,
                'sweeps': 2,
                'first_sweep_id': 'sweep-0',
                'last_sweep_id': 'sweep-1',
                'min_level': -55.0,
                'max_level': -45.0,
                'peak_sweep_id': 'sweep-1',
                'width': {
                    'bins': 2,
                    'min_hz': frequency,
                    'max_hz': frequency + 10_000,
                    'sweep_id': 'sweep-1',
                    'reaches_edge': False,
                },
            }],
        },
        'schedule': None,
        'not_established': [
            {'code': 'selection', 'text': 'Карточка относится к свипам, записанным в архив к моменту чтения.'},
            {'code': 'identification', 'text': 'Превышение порога на частоте не опознаёт источник.'},
            {'code': 'absence', 'text': 'Отсутствие превышений не означает отсутствия передатчика.'},
            {'code': 'probability', 'text': 'Короткие передачи между свипами могли остаться незамеченными.'},
            {'code': 'width', 'text': 'Ширина посчитана по отсчётам сетки строго выше того же порога.'},
        ],
    }
    return {
        'source': source_obj,
        'frequency_hz': frequency,
        'threshold_dbm': threshold,
        'max_gap_seconds': max_gap,
        'dossier': dossier,
    }


class CandidateDossierClientTests(unittest.TestCase):
    def test_validation_rendering_and_tamper_rejection(self):
        from radioinspector.windows.candidate_dossier import dossier_text, validate_dossier
        data = dossier_result(100_000_000, -60.0, None)
        self.assertIs(
            validate_dossier(data, ('session', 's'), frequency_hz=100_000_000, threshold_dbm=-60.0),
            data,
        )
        rendered = dossier_text(data)
        self.assertIn('Карточка кандидата по архиву сеанса', rendered)
        self.assertIn('d' * 64, rendered)

        for mutator in (
            lambda d: d['dossier'].update(method='wrong'),
            lambda d: d['source'].update(record_sha256='z' * 64),
            lambda d: d['dossier'].update(not_established=[
                e for e in d['dossier']['not_established'] if e['code'] != 'absence'
            ]),
            lambda d: d.update(frequency_hz=200_000_000),
        ):
            bad = dossier_result(100_000_000, -60.0, None)
            mutator(bad)
            with self.assertRaises(ValueError):
                validate_dossier(bad, ('session', 's'), frequency_hz=100_000_000, threshold_dbm=-60.0)

    def test_client_endpoint_and_panel_lossless_export(self):
        client = PlatformClient('http://localhost:8080')
        with patch.object(client, '_request', return_value={}) as request:
            client.candidate_dossier('a/b', 100_000_000, -60.0, stream_id='s-1', max_gap_seconds=2.5)
            self.assertEqual(request.call_args.args[:2], ('POST', '/sessions/a%2Fb/candidate-dossier'))
            self.assertEqual(request.call_args.args[2]['frequency_hz'], 100_000_000)
            self.assertEqual(request.call_args.args[2]['threshold_dbm'], -60.0)
            self.assertEqual(request.call_args.args[2]['max_gap_seconds'], 2.5)
            self.assertTrue(request.call_args.kwargs['preserve_data_json'])

        p = panel()
        p.exporting = False
        p.journal_button = Mock(); p.period_button = Mock(); p.dossier_button = Mock(); p.export_button = Mock()
        p.dossier_frequency = Mock(); p.dossier_frequency.get.return_value = '100000000'
        p.threshold = Mock(); p.threshold.get.return_value = '-60'
        p.journal_from = Mock(); p.journal_from.get.return_value = ''
        p.journal_until = Mock(); p.journal_until.get.return_value = ''
        p.journal_gap = Mock(); p.journal_gap.get.return_value = ''
        p.analyze_dossier()
        p.executor.submit.assert_called_once_with(
            p.app.client.candidate_dossier, 'session',
            100_000_000, -60.0, 's', None, None, None,
        )
        payload = dossier_result(100_000_000, -60.0, None)
        payload['dossier']['conditions']['large_meta'] = 9007199254740993
        raw_json = json.dumps(payload, ensure_ascii=False)
        p.future.set_result(AverageChangeResult(payload, raw_json))
        p.finish(p.generation)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'candidate-dossier.json'
            with patch('tkinter.filedialog.asksaveasfilename', return_value=str(path)) as dialog:
                p.export_result()
            self.assertEqual(dialog.call_args.kwargs['initialfile'], 'candidate-dossier.json')
            raw_saved = path.read_text(encoding='utf-8')
            self.assertIn('9007199254740993', raw_saved)
            parsed = json.loads(raw_saved)
            self.assertEqual(parsed['format'], 'openradioinspector-candidate-dossier')
            self.assertEqual(parsed['format_version'], 1)
            self.assertEqual(parsed['data']['frequency_hz'], 100_000_000)
            self.assertEqual(parsed['data']['dossier']['method'], 'archive_candidate_dossier')


def baseline_result(increase=6.0):
    source_obj = {
        'session_id': 'session',
        'stream_id': 's',
        'from': '2026-12-07T08:00:12Z',
        'until': None,
        'baseline_from': None,
        'baseline_until': '2026-12-07T08:00:12Z',
        'boundary': 6,
        'sweeps': 3,
        'baseline_sweeps': 3,
        'record_sha256': 'e' * 64,
        'baseline_sha256': 'f' * 64,
    }
    bin_entry = {
        'offset': 0,
        'frequency_hz': 100_000_000,
        'baseline_dbm': -90.0,
        'exceeding': 2,
        'samples': 3,
        'increase_db': 35.0,
        'level_dbm': -55.0,
        'sweep_id': 'sweep-4',
        'first_at': '2026-12-07T08:00:12Z',
        'last_at': '2026-12-07T08:00:13Z',
    }
    difference = {
        'method': 'archive_baseline_difference',
        'source': dict(source_obj),
        'conditions': {
            'session_id': 'session',
            'stream_id': 's',
            'from': '2026-12-07T08:00:12Z',
            'until': None,
            'started_at': '2026-12-07T08:00:12Z',
            'ended_at': '2026-12-07T08:00:14.500000Z',
            'duration_seconds': 2.5,
            'before_seconds': 0.0,
            'after_seconds': None,
            'sweeps': 3,
            'boundary': 6,
            'increase_db': increase,
            'comparison': 'at_least',
            'baseline': {
                'from': None,
                'until': '2026-12-07T08:00:12Z',
                'started_at': '2026-12-07T08:00:00Z',
                'ended_at': '2026-12-07T08:00:02.500000Z',
                'duration_seconds': 2.5,
                'before_seconds': None,
                'after_seconds': 9.5,
                'sweeps': 3,
            },
            'between_seconds': 9.5,
        },
        'runs': [{
            'started_at': '2026-12-07T08:00:12Z',
            'ended_at': '2026-12-07T08:00:14.500000Z',
            'duration_seconds': 2.5,
            'first_sweep_id': 'sweep-3',
            'last_sweep_id': 'sweep-5',
            'min_hz': 100_000_000,
            'max_hz': 100_200_000,
            'points': 3,
            'sweeps': 3,
            'compared': True,
            'baseline_sweeps': 3,
            'settings_variants': 1,
            'registered': {
                'increase_db': increase,
                'comparison': 'at_least',
                'exceeding_samples': 2,
                'samples': 9,
                'bins_with_exceedance': 1,
            },
            'baseline_levels': [-90.0, -91.0, -92.0],
            'bins': [bin_entry],
        }],
        'registered': {
            'increase_db': increase,
            'comparison': 'at_least',
            'exceeding_samples': 2,
            'samples': 9,
            'runs_compared': 1,
            'runs_without_baseline': 0,
        },
        'peak': dict(bin_entry, run=1),
        'not_established': [
            {'code': 'selection', 'text': 'Заключение относится к свипам, записанным в архив к моменту чтения.'},
            {'code': 'absence', 'text': '«Не обнаружено» не означает «отсутствует».'},
            {'code': 'probability', 'text': 'Вероятность обнаружения не оценивалась.'},
            {'code': 'missed_transmitter', 'text': 'Активный передатчик мог остаться незамеченным.'},
            {'code': 'polluted', 'text': 'Эталон — медиана по свипам эталонного периода.'},
            {'code': 'stale', 'text': 'Эталон мог устареть.'},
        ],
    }
    return {'source': source_obj, 'increase_db': increase, 'difference': difference}


class ArchiveBaselineClientTests(unittest.TestCase):
    def test_validation_rendering_and_tamper_rejection(self):
        from radioinspector.windows.archive_baseline import baseline_text, validate_baseline
        data = baseline_result(6.0)
        self.assertIs(
            validate_baseline(
                data, ('session', 's'), increase_db=6.0, baseline_until='2026-12-07T08:00:12Z',
            ),
            data,
        )
        rendered = baseline_text(data)
        self.assertIn('Отличия от эталона по архиву сеанса', rendered)
        self.assertIn('f' * 64, rendered)

        for mutator in (
            lambda d: d['difference'].update(method='wrong'),
            lambda d: d['source'].update(baseline_sha256='z' * 64),
            lambda d: d['difference'].update(not_established=[
                e for e in d['difference']['not_established'] if e['code'] != 'polluted'
            ]),
            lambda d: d.update(increase_db=12.0),
        ):
            bad = baseline_result(6.0)
            mutator(bad)
            with self.assertRaises(ValueError):
                validate_baseline(
                    bad, ('session', 's'), increase_db=6.0, baseline_until='2026-12-07T08:00:12Z',
                )

    def test_client_endpoint_and_panel_lossless_export(self):
        client = PlatformClient('http://localhost:8080')
        with patch.object(client, '_request', return_value={}) as request:
            client.archive_baseline(
                'a/b', 6.0, stream_id='s-1', baseline_until='2026-12-07T08:00:12Z',
            )
            self.assertEqual(request.call_args.args[:2], ('POST', '/sessions/a%2Fb/archive-baseline'))
            self.assertEqual(request.call_args.args[2]['increase_db'], 6.0)
            self.assertEqual(request.call_args.args[2]['baseline_until'], '2026-12-07T08:00:12Z')
            self.assertEqual(request.call_args.args[2]['from'], '2026-12-07T08:00:12Z')
            self.assertTrue(request.call_args.kwargs['preserve_data_json'])

        p = panel()
        p.exporting = False
        p.journal_button = Mock(); p.period_button = Mock(); p.dossier_button = Mock()
        p.baseline_button = Mock(); p.export_button = Mock()
        p.baseline_from = Mock(); p.baseline_from.get.return_value = ''
        p.baseline_until = Mock(); p.baseline_until.get.return_value = '2026-12-07T08:00:12Z'
        p.baseline_increase = Mock(); p.baseline_increase.get.return_value = '6'
        p.journal_from = Mock(); p.journal_from.get.return_value = ''
        p.journal_until = Mock(); p.journal_until.get.return_value = ''
        p.analyze_baseline()
        p.executor.submit.assert_called_once_with(
            p.app.client.archive_baseline, 'session',
            6.0, 's', None, '2026-12-07T08:00:12Z', '2026-12-07T08:00:12Z', None,
        )
        payload = baseline_result(6.0)
        payload['difference']['conditions']['large_meta'] = 9007199254740993
        raw_json = json.dumps(payload, ensure_ascii=False)
        p.future.set_result(AverageChangeResult(payload, raw_json))
        p.finish(p.generation)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'archive-baseline.json'
            with patch('tkinter.filedialog.asksaveasfilename', return_value=str(path)) as dialog:
                p.export_result()
            self.assertEqual(dialog.call_args.kwargs['initialfile'], 'archive-baseline.json')
            raw_saved = path.read_text(encoding='utf-8')
            self.assertIn('9007199254740993', raw_saved)
            parsed = json.loads(raw_saved)
            self.assertEqual(parsed['format'], 'openradioinspector-baseline-difference')
            self.assertEqual(parsed['format_version'], 1)
            self.assertEqual(parsed['data']['increase_db'], 6.0)
            self.assertEqual(parsed['data']['difference']['method'], 'archive_baseline_difference')
