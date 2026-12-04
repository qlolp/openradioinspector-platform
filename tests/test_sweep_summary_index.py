"""Shared SQLite history projections must preserve raw spectra and old writers."""
import copy
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from radioinspector.contracts import Sweep
from radioinspector.session_service import SessionService
from radioinspector.session_store import SQLiteSessionStore
from radioinspector import sweep_summaries
from tests.test_platform import session_payload


class SweepSummaryIndexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / 'archive.sqlite')
        self.store = SQLiteSessionStore(self.path)
        self.service = SessionService(store=self.store)
        self.addCleanup(self.service.close)
        self.session = self.service.create_session(session_payload())

    def source(self, identifier):
        return Sweep.from_dict(dict(
            id=identifier, session_id=self.session.id, stream_id=self.session.streams[0].id,
            interval=dict(started_at='2026-11-30T22:00:00.123456+03:00',
                          ended_at='2026-11-30T22:00:01+03:00'),
            frequencies_hz=[100, 200, 300, 400], levels=[-12.25, -0.0, 0.0, -20.5],
            level_unit='dBm', settings={'calibration': {'names': ['original']}}))

    def test_warm_page_never_decodes_raw_and_preserves_first_peak_and_metadata(self):
        values = [self.source(name) for name in ('é', 'e\u0301')]
        self.service.ingest_sweeps(values)
        with patch.object(self.store, '_sweep_from_row', side_effect=AssertionError('read raw vectors')):
            items = self.service.sweep_summaries(self.session.id, min_hz=400)['items']
        self.assertEqual(items, [sweep_summaries.summary(sweep) for sweep in values])
        self.assertEqual(math.copysign(1, items[0]['peak_level']), -1)

    def test_cold_rows_read_immediately_and_backfill_resumes_in_bounded_transactions(self):
        values = [self.source(str(n)) for n in range(5)]
        self.service.ingest_sweeps(values)
        db = self.store._connection
        with db:
            db.execute('DELETE FROM ori_sweep_summaries_v1')
        def count():
            return db.execute('SELECT COUNT(*) FROM ori_sweep_summaries_v1').fetchone()[0]
        self.assertEqual(len(self.service.sweep_summaries(self.session.id)['items']), 5)
        self.assertEqual(count(), 0)
        self.assertEqual(sweep_summaries.backfill(self.store, 2), 2)
        self.assertEqual(count(), 2)
        self.assertEqual(sweep_summaries.backfill(self.store, 2), 2)
        self.assertEqual(sweep_summaries.backfill(self.store, 2), 1)
        self.assertEqual(sweep_summaries.backfill(self.store, 2), 0)
        with db:
            db.execute("UPDATE sweeps SET levels_json='[7,8,9,10]' WHERE id='0'")
        item = self.service.sweep_summaries(self.session.id)['items'][-1]
        self.assertEqual((count(), item['peak_frequency_hz'], item['peak_level']), (4, 400, 10))
        self.assertEqual(sweep_summaries.backfill(self.store, 1), 1)
        self.assertEqual(count(), 5)

    def test_reassigned_grid_is_validated_before_a_batch_can_commit_or_publish(self):
        for persistent in (False, True):
            service = self.service if persistent else SessionService()
            if not persistent:
                self.addCleanup(service.close)
                service.create_session(dict(session_payload(), id=self.session.id,
                    streams=[dict(id=self.session.streams[0].id, device='synthetic',
                                  role='spectrum_analyzer', level_unit='dBm')]))
            count = service.health()['last_event_id']
            invalid = self.source('invalid')
            invalid.frequencies_hz = (100, 300, 200, 400)
            with self.subTest(persistent=persistent), self.assertRaises(ValueError):
                service.ingest_sweeps([self.source('valid'), invalid])
            self.assertEqual(service.health()['last_event_id'], count)
            self.assertEqual(service.list_sweeps(self.session.id), [])

    def test_cached_and_cold_reads_normalize_native_unit_identically(self):
        self.service.ingest_sweep(self.source('native'))
        with self.store._connection as db:
            db.execute("UPDATE sweeps SET level_unit=' dBm ' WHERE id='native'")
        cold = self.service.sweep_summaries(self.session.id)
        self.assertEqual(cold['items'][0]['level_unit'], 'dBm')
        sweep_summaries.backfill(self.store, 1)
        self.assertEqual(self.service.sweep_summaries(self.session.id), cold)

    def test_failed_event_rolls_back_projection_and_sequence(self):
        self.service.ingest_sweep(self.source('exists'))
        event_count = len(self.service.events())
        with self.assertRaises(ValueError):
            self.service.ingest_sweeps([self.source('new'), self.source('exists')])
        db = self.store._connection
        for table in ('sweeps', 'ori_sweep_summaries_v1', 'sweep_ingestion'):
            self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 1)
        self.assertEqual(len(self.service.events()), event_count)

    def test_caller_cannot_change_a_snapshot_after_the_write_begins(self):
        sample = self.source('snapshot')
        expected = copy.deepcopy(sample)
        persist = self.store.record_sweep
        def change_caller_then_persist(snapshot, *, event):
            sample.settings['calibration']['names'].append('concurrent caller')
            sample.levels = (-1., -2., -3., -4.)
            return persist(snapshot, event=event)
        with patch.object(self.store, 'record_sweep', side_effect=change_caller_then_persist):
            result = self.service.ingest_sweep(sample)
        self.assertEqual(result, expected)
        self.assertEqual(self.store.get_sweep(sample.id, session_id=sample.session_id), expected)
        self.assertEqual(self.service.events()[-1].payload['sweep']['levels'], list(expected.levels))

    def test_record_and_event_own_nested_settings_on_single_and_batch_ingest(self):
        for index, batch in enumerate((False, True)):
            sweep = self.source(f'own-{index}')
            expected = copy.deepcopy(sweep)
            result = self.service.ingest_sweeps([sweep])[0] if batch else self.service.ingest_sweep(sweep)
            sweep.settings['calibration']['names'].append('caller')
            result.settings['calibration']['names'].append('result')
            result.interval.ended_at = result.interval.started_at
            event = self.service.events()[-1].payload['sweep']
            self.assertEqual(event['settings'], expected.settings)
            self.assertEqual(self.store.get_sweep(expected.id, session_id=expected.session_id), expected)
