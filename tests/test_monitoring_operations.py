import hashlib
import hmac
import http.server
import json
import threading
import unittest
import urllib.error
from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from radioinspector.contracts import utc_now
from tests import test_monitoring_guard as guard_tests
from tests.test_monitoring_detector import sweep


class WebhookStartupTests(unittest.TestCase):
    def test_transport_initialization_failure_affects_only_a_due_delivery(self):
        factory = 'radioinspector.monitoring.operations.urllib.request.build_opener'
        with patch(factory, side_effect=OSError('trust store unavailable')) as build:
            guard_tests.GuardTests.setUp(self)
            project_id = self.project['id']
            event = dict(id='disabled', kind='impulse', center_frequency_hz=100000000)
            self.service.notify_event(self.project, event)
            self.assertFalse(self.service.deliver_one())
            self.service.update_settings(project_id, dict(webhook=dict(
                enabled=True, url='https://example.invalid/hook', secret='fixture-secret')))
            self.assertFalse(self.service.deliver_one())
            build.assert_not_called()

            alert_id = self.service.notify_event(self.service.project(project_id), dict(event, id='enabled'))

            def delivery():
                return next(item['delivery'] for item in self.service.alerts(project_id, {})['items']
                            if item['id'] == alert_id)

            now = utc_now()
            self.assertTrue(self.service.deliver_one(now))
            build.assert_called_once()
            pending = delivery()
            self.assertEqual((pending['state'], pending['attempts'], pending['last_error']),
                             ('pending', 1, 'network_error'))
            build.side_effect = None
            build.return_value.open.return_value.__enter__.return_value.status = 204
            self.assertTrue(self.service.deliver_one(now + timedelta(minutes=1)))
            self.assertEqual(build.call_count, 2)
            sent = delivery()
            self.assertEqual((sent['state'], sent['attempts']), ('sent', 2))


class OperationalTests(unittest.TestCase):
    setUp=guard_tests.GuardTests.setUp

    def test_storage_checks_space_before_device_start_and_never_deletes(self):
        with patch('radioinspector.monitoring.operations.shutil.disk_usage',return_value=SimpleNamespace(free=0)):
            report=self.service.storage_report(self.project['id'],probe=True)
        self.assertFalse(report['ready']);self.assertFalse(report['automatic_deletion'])
        self.assertEqual(self.workers.active_count,0)

    def test_forecast_samples_stored_arrays_and_reports_wal_separately(self):
        from tests.test_monitoring_detector import sweep

        project_id = self.project['id']
        empty = self.service.storage_report(project_id)
        self.assertEqual(empty['sampled_sweeps'], 0)
        self.assertIsNone(empty['mean_stored_sweep_bytes'])
        self.assertIsNone(empty['projected_bytes_per_day'])
        samples = [sweep(i, session=self.session.id, stream=self.project['analyzer_stream_id']) for i in range(2)]
        for sample in samples:
            self.sessions.ingest_sweep(sample)
        report = self.service.storage_report(project_id)
        expected = sum(len(json.dumps(list(values), separators=(',', ':')).encode('utf-8'))
                       for values in (samples[0].frequencies_hz, samples[0].levels))
        self.assertEqual(report['sampled_sweeps'], 2)
        self.assertEqual(report['mean_stored_sweep_bytes'], expected)
        self.assertGreater(report['bytes_per_second'], 0)
        self.assertEqual(report['projected_bytes_per_day'], report['bytes_per_second'] * 86400)
        self.assertGreaterEqual(report['wal_bytes'], 0)

    def test_flat_archive_without_sweeps_has_an_unknown_rate(self):
        with patch('radioinspector.monitoring.operations.time.monotonic_ns', return_value=100_000_000_000) as clock:
            first = self.service.storage_report(self.project['id'])
            clock.return_value = 106_000_000_000
            idle = self.service.storage_report(self.project['id'])
        self.assertEqual(idle['capacity']['database_bytes'], first['capacity']['database_bytes'])
        self.assertEqual(idle['sampled_sweeps'], 0)
        for field in ('bytes_per_second', 'projected_bytes_per_day', 'estimated_retention_seconds'):
            self.assertIsNone(idle[field])

    def test_forecast_reads_only_recent_captures_from_the_requested_stream(self):
        from radioinspector.monitoring.storage_sample import _query

        session = self.sessions.create_session({
            'name': 'Forecast fixture',
            'streams': [{'id': stream, 'role': 'spectrum_analyzer', 'device': 'synthetic',
                         'level_unit': 'dBm'} for stream in ('sparse', 'busy')],
        })
        store = self.sessions._store
        early = sweep(1, session=session.id, stream='sparse')
        late = sweep(2, session=session.id, stream='sparse')
        # Historical rows can use a different offset from the normalized time index.
        # The next thousand sweeps all belong to the other stream.
        with store._measurement_transaction():
            for sample in (late, early):
                store._insert_sweep(sample)
            offset = timezone(timedelta(hours=3))
            store._connection.execute(
                "UPDATE sweeps SET started_at=?, ended_at=? WHERE id=?",
                (early.interval.started_at.astimezone(offset).isoformat(),
                 early.interval.ended_at.astimezone(offset).isoformat(), early.id),
            )
            store._insert_sweep(sweep(9000, session=session.id, stream='busy'))
            for index in range(3, 1027):
                store._insert_sweep(sweep(index, session=session.id, stream='busy'))

        def canonical(stamp):
            return stamp.isoformat(timespec='microseconds').replace('+00:00', 'Z')

        with store.read_snapshot() as db:
            for stream, expected in [('sparse', 2), ('absent', 0)]:
                steps = 0

                def count_steps():
                    nonlocal steps
                    steps += 100
                    return 0

                db.set_progress_handler(count_steps, 100)
                try:
                    row = db.execute(_query(), (session.id, stream)).fetchone()
                finally:
                    db.set_progress_handler(None, 0)
                self.assertEqual(row[0], expected)
                self.assertLess(steps, 1000, f'{stream} scanned unrelated history')
                if stream == 'sparse':
                    self.assertEqual(tuple(row[3:6]), (canonical(early.interval.started_at),
                                                      canonical(late.interval.ended_at), canonical(late.interval.started_at)))
            dense = db.execute(_query(), (session.id, 'busy')).fetchone()
            self.assertEqual(dense[0], 128)
            self.assertEqual(tuple(dense[3:6]), (canonical(sweep(899).interval.started_at),
                                                canonical(sweep(1026).interval.ended_at), canonical(sweep(1026).interval.started_at)))

    def test_month_prices_both_streams_and_preserves_the_primary_duty_forecast(self):
        from tests.test_persistence import observation_payload

        sid = self.session.id
        analyzer = self.project['analyzer_stream_id']
        receiver = self.project['receiver_stream_id']
        report = lambda: self.service.storage_report(self.project['id'])
        for i in range(2):
            self.sessions.ingest_sweep(sweep(i, session=sid, stream=analyzer))
        partial = report()
        month = partial['budget_30d']
        self.assertGreater(partial['bytes_per_second'], 0)
        self.assertEqual(month['status'], 'unknown')
        self.assertEqual([s['sample_count'] for s in month['sources']], [2, 0])
        self.assertIsNone(month['shortfall_bytes'])

        for i in range(2):
            record = observation_payload(sid, receiver, i)
            record['interval'] = {'started_at': '2026-01-02T01:00:00.000001+01:00',
                                  'ended_at': '2026-01-02T00:00:00.100001Z'}
            self.sessions.ingest_observation(record)
        self.assertIsNone(report()['budget_30d']['sources'][1]['bytes_per_day'])
        record = observation_payload(sid, receiver, 2)
        record['interval'] = {'started_at': '2026-01-02T00:00:01.000001Z',
                              'ended_at': '2026-01-02T00:00:01.000002Z'}
        self.sessions.ingest_observation(record)
        with patch('radioinspector.monitoring.operations.shutil.disk_usage',
                   return_value=SimpleNamespace(free=10**15)) as usage:
            month = report()['budget_30d']
            a, r = month['sources']
            self.assertEqual((a['kind'], a['level_unit'], r['kind'], r['level_unit']),
                             ('analyzer', 'dBm', 'ardv1', 's_meter_count'))
            self.assertEqual((r['started_at'], r['ended_at']),
                             ('2026-01-02T00:00:00.000001Z', '2026-01-02T00:00:01.000002Z'))
            numerator = 2 * (r['sampled_bytes'] + 256 * 3) * 86_400_000_000
            self.assertEqual(r['bytes_per_day'], (numerator + 1_000_000) // 1_000_001)
            daily = a['bytes_per_day'] + r['bytes_per_day']
            self.assertEqual(month['bytes_per_day'], daily)
            self.assertEqual(month['required_free_bytes'], month['minimum_free_bytes'] + month['wal_reserve_bytes'] + daily * 30)
            usage.return_value.free = month['required_free_bytes'] - 1
            short = report()
            self.assertEqual((short['budget_30d']['status'], short['budget_30d']['shortfall_bytes'],
                              short['budget_30d']['available_days']), ('shortfall', 1, 29))
            self.assertTrue(short['ready'])
            usage.side_effect = OSError('volume offline')
            self.assertEqual(report()['budget_30d']['status'], 'unknown')

    def test_month_costs_wal_peak_and_copies_once_and_compares_both_limits_exactly(self):
        from radioinspector.monitoring.storage_sample import CapacitySamples, storage_budget

        samples = CapacitySamples()
        size = (1 << 53) + 7
        samples.observe(0, size - 9, 140, 180)
        _, observed, peak, allocation_peak = samples.observe(6_000_000_000, size, 120, 110)
        self.assertEqual((observed, peak, allocation_peak), (129600, 140, 180))
        _, _, peak, allocation_peak = samples.observe(90_000_000_000, size, 99, 100)
        self.assertEqual((peak, allocation_peak), (140, 180))
        config = dict(minimum_free_bytes=56, reserve_backup=True, reserve_restore=True)
        rate = observed
        need = 56 + 80 + 2 * size + 3 * 30 * rate
        capacity = dict(database_bytes=size, max_database_bytes=size + 30 * rate - 3)
        def report(rate, free, allocation):
            return storage_budget('session', [dict(bytes_per_day=rate)], capacity, config, free=free,
                                  wal=99, peak=peak, observed_daily=observed, allocated=allocation,
                                  allocation_peak=allocation_peak)
        month = report(1, need - 1, 100)
        self.assertEqual((month['backup_reserve_bytes'], month['restore_reserve_bytes']), (size + 30 * rate,) * 2)
        self.assertEqual((month['wal_reserve_bytes'], month['required_free_bytes']), (80, need))
        self.assertEqual((month['available_days'], month['filesystem_shortfall_bytes'],
                          month['quota_shortfall_bytes'], month['shortfall_bytes']), (29, 1, 3, 3))
        capacity['max_database_bytes'] = size - 1
        month = report(1, need, 100)
        self.assertEqual((month['available_days'], month['quota_shortfall_bytes']), (0, 30 * rate + 1))
        fallback = report(1, need, None)
        self.assertEqual((fallback['wal_reserve_basis'], fallback['wal_reserve_bytes']), ('file_length', 41))
        month = report(None, need, 100)
        self.assertEqual(month['status'], 'unknown')
        self.assertIsNone(month['bytes_per_day'])

    def test_receiver_window_seeks_stream_and_normalizes_offset_timestamps_inside_limit(self):
        from radioinspector.contracts import ReceiverObservation
        from radioinspector.monitoring.storage_sample import _query
        from tests.test_persistence import observation_payload

        receiver = self.project['receiver_stream_id']
        other = self.sessions.create_session({'name': 'Other', 'streams': [
            {'id': 'busy-rx', 'role': 'receiver', 'device': 'fixture', 'level_unit': 's_meter_count'}]})
        store = self.sessions._store
        with store._measurement_transaction():
            for i in range(140):
                store._insert_observation(ReceiverObservation.from_dict(observation_payload(other.id, 'busy-rx', i)))
            for i in (501, 502):
                store._insert_observation(ReceiverObservation.from_dict(observation_payload(self.session.id, receiver, i)))
            store._connection.execute("UPDATE observations SET started_at=?, ended_at=? WHERE id='observation-501'",
                                      ('2026-05-12T01:02:03.100001+05:00', '2026-05-12T01:02:05.000001+05:00'))
        with store.read_snapshot() as db:
            actual = db.execute(_query(True), (other.id, 'busy-rx')).fetchone()
            self.assertEqual(actual[0], 128)
            for stream, session, count in ((receiver, self.session.id, 2), (receiver, other.id, 0), ('missing', self.session.id, 0)):
                steps = []
                db.set_progress_handler(lambda: steps.append(100) or 0, 100)
                try:
                    row = db.execute(_query(True), (session, stream)).fetchone()
                finally:
                    db.set_progress_handler(None, 0)
                self.assertEqual(row[0], count)
                self.assertLess(sum(steps), 1000)
                if count:
                    self.assertEqual(row[3], '2026-05-11T20:02:03.100001Z')

    def test_dense_receiver_window_follows_insertion_with_mixed_historical_offsets(self):
        from radioinspector.contracts import ReceiverObservation
        from radioinspector.monitoring.storage_sample import _query
        from tests.test_persistence import observation_payload

        receiver = self.project['receiver_stream_id']
        other = self.sessions.create_session({'name': 'Other', 'streams': [
            {'id': 'other-rx', 'role': 'receiver', 'device': 'fixture', 'level_unit': 's_meter_count'}]})
        store = self.sessions._store
        with store._measurement_transaction():
            for i in range(130):
                store._insert_observation(ReceiverObservation.from_dict(
                    observation_payload(self.session.id, receiver, i)))
                # The first 128 have later local wall clocks and earlier UTC instants.
                timestamp = ('2026-11-10T13:00:00.000001+14:00' if i < 128 else
                             f'2026-11-09T12:00:0{i-127}.000002-12:00')
                store._connection.execute('UPDATE observations SET started_at=?,ended_at=? WHERE id=?',
                                          (timestamp, timestamp, f'observation-{i}'))
            for i in range(1000, 2050):
                store._insert_observation(ReceiverObservation.from_dict(observation_payload(other.id, 'other-rx', i)))
        with store.read_snapshot() as db:
            plan = '\n'.join(row[3] for row in db.execute('EXPLAIN QUERY PLAN ' + _query(True),
                                                         (self.session.id, receiver)))
            self.assertIn('COVERING INDEX ori_observations_arrival_v1', plan)
            self.assertNotIn('TEMP B-TREE', plan)
            sample = db.execute(_query(True), (self.session.id, receiver)).fetchone()
            self.assertEqual(sample[0], 128)
            self.assertEqual(tuple(sample[3:6]), ('2026-11-09T23:00:00.000001Z',
                             '2026-11-10T00:00:02.000002Z', '2026-11-10T00:00:02.000002Z'))

    def test_settings_never_echo_webhook_secret_and_invalid_request_is_atomic(self):
        value=self.service.update_settings(self.project['id'],dict(webhook=dict(enabled=True,url='http://127.0.0.1/hook',secret='private-fixture-secret')))
        self.assertTrue(value['webhook']['secret_configured']);self.assertNotIn('private-fixture-secret',json.dumps(value))
        before=self.service.project(self.project['id'])
        with self.assertRaises(ValueError):self.service.update_settings(self.project['id'],dict(autostart=True,archive={'minimum_free_bytes':-1}))
        self.assertEqual(self.service.project(self.project['id']),before)

    def test_persistent_outbox_stable_id_signature_bounded_retries_and_ack(self):
        captures=[]
        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body=self.rfile.read(int(self.headers['Content-Length']));captures.append((dict(self.headers),body))
                self.send_response(503 if len(captures)<2 else 204);self.end_headers()
            def log_message(self,*args):pass
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Hook)
        thread=threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01},daemon=True);thread.start()
        self.addCleanup(thread.join,3);self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        self.service.update_settings(self.project['id'],dict(webhook=dict(enabled=True,url=f'http://127.0.0.1:{server.server_port}/hook',secret='fixture-secret')))
        project=self.service.project(self.project['id']);event=dict(id='event',kind='impulse',center_frequency_hz=100000000)
        identifier=self.service.notify_event(project,event)
        self.assertEqual(identifier,self.service.notify_event(project,event))
        self.assertEqual(len(self.service.alerts(project['id'],{})['items']),1)
        now=utc_now();self.assertTrue(self.service.deliver_one(now))
        self.assertEqual(self.service.alerts(project['id'],{})['items'][0]['delivery']['state'],'pending')
        self.assertFalse(self.service.deliver_one(now))
        self.assertTrue(self.service.deliver_one(now+timedelta(minutes=1)))
        alert=self.service.alerts(project['id'],{})['items'][0]
        self.assertEqual(alert['delivery']['state'],'sent');self.assertEqual(alert['delivery']['attempts'],2)
        headers,body=captures[0]
        self.assertEqual(headers['X-Openradioinspector-Notification-Id'],identifier)
        self.assertEqual(headers['X-Openradioinspector-Signature'],'sha256='+hmac.new(b'fixture-secret',body,hashlib.sha256).hexdigest())
        self.assertEqual(captures[0][1],captures[1][1])
        self.service.acknowledge_alert(project['id'],identifier,{})
        self.assertIsNotNone(self.service.alerts(project['id'],{})['items'][0]['acknowledged_at'])

    def test_restart_does_not_replay_stale_investigations_and_autostart_is_opt_in(self):
        project=self.service.project(self.project['id']);project.update(state='armed',coverage='wide',resume_requested=True)
        self.service.store.put('project',project)
        event=dict(id='stale',project_id=project['id'],created_at='2026-01-01T00:00:00Z',analysis={'state':'queued'})
        self.service.store.put('event',event)
        with patch.object(self.service,'arm') as arm:self.service._recover_projects();arm.assert_not_called()
        self.assertEqual(self.service.project(project['id'])['state'],'interrupted')
        self.assertEqual(self.service.store.get('event','stale')['analysis']['state'],'interrupted')
        self.assertEqual(self.workers.active_count,0)

    def ready_project(self):
        for i in range(20):self.sessions.ingest_sweep(sweep(i,session=self.session.id,stream=self.session.streams[0].id))
        self.service.create_baseline(self.project['id'],dict(name='Quiet',location='Room',confirm=True))
        return self.service.project(self.project['id'])

    def test_opted_in_restart_creates_fresh_run_but_disarm_removes_restart_intent(self):
        project=self.ready_project();project.update(state='armed',autostart=True,resume_requested=True)
        self.service.store.put('project',project)
        with patch.object(self.service,'_launch_guard'):
            self.service._recover_projects()
        resumed=self.service.project(project['id'])
        self.assertEqual(resumed['state'],'armed');self.assertNotEqual(resumed['active_session_id'],project['active_session_id'])
        self.service.disarm(project['id'],{})
        self.assertFalse(self.service.project(project['id'])['resume_requested'])

    def test_degraded_restart_obeys_opt_in_and_does_not_leave_stale_coverage(self):
        project=self.ready_project()
        for enabled in (False,True):
            project=self.service.project(project['id']);project.update(state='degraded',coverage='wide',autostart=enabled,resume_requested=False)
            self.service.store.put('project',project)
            with patch.object(self.service,'_launch_guard'):
                self.service._recover_projects()
            recovered=self.service.project(project['id'])
            self.assertEqual(recovered['state'],'armed' if enabled else 'interrupted')
            if enabled:self.service.disarm(project['id'],{})

    def test_missing_archive_budget_rejects_arm_without_starting_devices(self):
        project=self.ready_project()
        with patch('radioinspector.monitoring.operations.shutil.disk_usage',return_value=SimpleNamespace(free=0)):
            with self.assertRaises(ValueError):self.service.arm(project['id'],{})
        self.assertEqual(self.workers.active_count,0)
        self.assertEqual(len(self.sessions.list_sweeps(self.session.id)),20)

    def test_readonly_probe_rolls_back_and_reports_unavailable_write(self):
        db=self.sessions._store._connection
        db.execute('PRAGMA query_only=ON')
        try:self.assertFalse(self.service.storage_report(self.project['id'],probe=True)['ready'])
        finally:db.execute('PRAGMA query_only=OFF')
        self.assertFalse(db.in_transaction)

    def test_final_delivery_crash_becomes_terminal_without_unbounded_retry(self):
        self.service.update_settings(self.project['id'],dict(webhook=dict(enabled=True,url='http://127.0.0.1/hook',secret='fixture-secret')))
        identifier=self.service.notify_event(self.service.project(self.project['id']),dict(id='last',kind='impulse',center_frequency_hz=100000000))
        with self.service.store.transaction():
            self.service.store.db.execute("UPDATE monitoring_notifications SET state='delivering',attempts=5,lease_until='2000-01-01T00:00:00.000000Z' WHERE id=?",(identifier,))
        with patch.object(self.service, '_delivery_opener') as opener:
            self.service.deliver_one()
            opener.open.assert_not_called()
        alert=self.service.alerts(self.project['id'],{})['items'][0]
        self.assertEqual(alert['delivery']['state'],'failed');self.assertEqual(alert['delivery']['attempts'],5)
        self.assertEqual(alert['delivery']['last_error'],'last_attempt_interrupted')

    def test_late_delivery_cannot_overwrite_newer_success(self):
        self.service.update_settings(self.project['id'],dict(webhook=dict(enabled=True,url='http://127.0.0.1/hook',secret='fixture-secret')))
        identifier=self.service.notify_event(self.service.project(self.project['id']),dict(id='overlap',kind='impulse',center_frequency_hz=100000000))
        with self.service.store.transaction():self.service.store.db.execute('UPDATE monitoring_notifications SET attempts=3 WHERE id=?',(identifier,))
        entered=threading.Event();release=threading.Event();calls=[]
        class Response:
            status=204
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self,n):return b''
        def open_request(*args,**kwargs):
            calls.append(True)
            if len(calls)==1:
                entered.set();release.wait(3);raise urllib.error.HTTPError('private-url',503,'fixture',{},None)
            return Response()
        now=utc_now()
        with patch('radioinspector.monitoring.operations.urllib.request.build_opener') as build:
            build.return_value.open.side_effect = open_request
            first=threading.Thread(target=lambda:self.service.deliver_one(now));first.start();self.assertTrue(entered.wait(2))
            self.assertTrue(self.service.deliver_one(now+timedelta(seconds=31)))
            release.set();first.join(3)
            build.assert_called_once()
        alert=self.service.alerts(self.project['id'],{})['items'][0]
        self.assertEqual(alert['delivery']['state'],'sent');self.assertEqual(alert['delivery']['attempts'],5)

    def test_write_failure_is_critical_even_when_both_roles_are_manual(self):
        from tests.test_monitoring_research import ResearchTests
        from tests.test_device_workers import wait_until
        project=ResearchTests.prepare(self)
        self.service.manual_acquire(project['id'],{'role':'receiver'})
        self.service.manual_acquire(project['id'],{'role':'analyzer'})
        db=self.sessions._store._connection;db.execute('PRAGMA query_only=ON')
        try:
            wait_until(lambda:bool(self.service.guard_status(project['id'])['error']),'archive failure visible')
            status=self.service.guard_status(project['id']);self.assertFalse(status['active'])
            self.assertEqual(status['project']['state'],'error')
            alerts=self.service.alerts(project['id'],{})['items']
            self.assertTrue(any(x['severity']=='critical' for x in alerts))
        finally:db.execute('PRAGMA query_only=OFF')
        self.service.disarm(project['id'],{})

if __name__=='__main__':unittest.main()
