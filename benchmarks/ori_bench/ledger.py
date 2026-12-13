"""A disk-backed offered-input ledger, separate from every canonical archive."""
from __future__ import annotations

from contextlib import contextmanager
import sqlite3
import threading
import time

from .metrics import Histogram
from .source import identifier


class _WriteTiming:
    """Bounded counters for successful ledger transactions. Never store input values."""
    def __init__(self):
        self.lock_wait = Histogram()
        self.statement = Histogram()
        self.commit = Histogram()
        self.longest = []

    def add(self, start, acquired, executed, committed):
        self.lock_wait.add((acquired - start) / 1e6)
        self.statement.add((executed - acquired) / 1e6)
        self.commit.add((committed - executed) / 1e6)
        duration = committed - start
        if len(self.longest) < 8 or duration > self.longest[-1]['duration_ns']:
            self.longest.append(dict(start_ns=start, end_ns=committed, duration_ns=duration,
                                     lock_wait_ns=acquired - start, statement_ns=executed - acquired,
                                     commit_ns=committed - executed))
            self.longest.sort(key=lambda row: row['duration_ns'], reverse=True)
            del self.longest[8:]

    def report(self):
        return dict(lock_wait_ms=self.lock_wait.report(), statement_ms=self.statement.report(),
                    commit_ms=self.commit.report(), longest=list(self.longest))


class Ledger:
    def __init__(self,path,*,existing=False):
        self.write_timing = {name: _WriteTiming() for name in ('offer', 'offer_many', 'status')}
        self.producer_queue = None
        self.transport_failure_samples = []
        self.producer_connect_counts = dict(requests=0, attempts=0, connect_timeouts=0, no_buffers=0)
        self.producer_connect_samples = []
        if existing:
            check=sqlite3.connect(path.resolve().as_uri()+'?mode=ro&immutable=1',uri=True)
            try:
                if check.execute('PRAGMA application_id').fetchone()[0]!=0x4f524942 \
                        or check.execute('PRAGMA user_version').fetchone()[0] not in (1, 2) \
                        or {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}!={'offers','rendered'}:
                    raise ValueError('Not an owned benchmark ledger')
            finally:check.close()
        self.db=sqlite3.connect(path.resolve().as_uri()+'?mode=rw',uri=True,check_same_thread=False) \
            if existing else sqlite3.connect(path,check_same_thread=False)
        self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL');self.db.execute('PRAGMA synchronous=FULL')
        if existing:
            self.lock=threading.RLock();return
        self.db.executescript('''PRAGMA user_version=2; PRAGMA application_id=1330792770;
            CREATE TABLE offers(id TEXT PRIMARY KEY,kind TEXT,idx INTEGER,
            offered_ns INTEGER,offered_wall_ns INTEGER,due_ns INTEGER,status TEXT,http_status INTEGER,
            acknowledged_ns INTEGER,frames INTEGER,verified INTEGER DEFAULT 0,listed INTEGER DEFAULT 0,
            dequeued_ns INTEGER,request_started_ns INTEGER,response_ns INTEGER,verified_ns INTEGER);
            CREATE INDEX offer_kind_index ON offers(kind,idx);
            CREATE TABLE rendered(id TEXT,client TEXT,rendered_wall_ns INTEGER,PRIMARY KEY(id,client));''')
        self.lock=threading.RLock()

    @contextmanager
    def _write(self, operation, start_ns):
        # Preserve the same serialized WAL/FULL transaction and rollback behavior.
        # SQLite's own busy-handler time is part of statement/commit, not the RLock wait.
        with self.lock:
            acquired = time.monotonic_ns()
            with self.db:
                yield
                executed = time.monotonic_ns()
            self.write_timing[operation].add(start_ns, acquired, executed, time.monotonic_ns())

    def producer_diagnostics(self):
        with self.lock:
            timings = {op: timer.report() for op, timer in self.write_timing.items()}
        return dict(ledger=timings, queue=self.producer_queue.report() if self.producer_queue is not None
                    else {'status': 'unmeasured'})

    def offer(self,config,kind,index,due_ns):
        now=time.monotonic_ns()
        with self._write('offer', now):
            self.db.execute('INSERT INTO offers(id,kind,idx,offered_ns,offered_wall_ns,due_ns,status,http_status,acknowledged_ns,frames) VALUES (?,?,?,?,?,?,?,?,?,?)',
                (identifier(config,kind,index),kind,index,now,time.time_ns(),due_ns,'queued',None,None,
                 config.audio_bounds(index)[1] if kind=='audio' else 0))
        return now
    def status(self,identifier,status,http_status=None,stages=None):
        with self._write('status', time.monotonic_ns()):
            if stages is not None:
                self.db.execute('''UPDATE offers SET status=?,http_status=?,acknowledged_ns=?,
                    dequeued_ns=?,request_started_ns=?,response_ns=?,verified_ns=? WHERE id=?''',
                    (status, http_status, time.monotonic_ns(), *stages, identifier))
                return
            self.db.execute('UPDATE offers SET status=?,http_status=?,acknowledged_ns=? WHERE id=?',
                (status,http_status,time.monotonic_ns(),identifier))
    def transport_failure(self, identifier, error, started_ns, stages=None):
        failed_ns = time.monotonic_ns()
        self.status(identifier, 'transport_unknown', None, stages)
        with self.lock:
            if len(self.transport_failure_samples) < 32:
                self.transport_failure_samples.append(dict(id=identifier, **error.details,
                    started_monotonic_ns=started_ns, failed_monotonic_ns=failed_ns,
                    elapsed_ms=(failed_ns - started_ns) / 1_000_000))
    def producer_connect(self, identifier, attempts):
        if not attempts:
            return
        with self.lock:
            self.producer_connect_counts['requests'] += 1
            self.producer_connect_counts['attempts'] += len(attempts)
            timeouts = sum(attempt['outcome'] == 'timeout' for attempt in attempts)
            no_buffers = sum(attempt['outcome'] == 'no_buffers' for attempt in attempts)
            self.producer_connect_counts['connect_timeouts'] += timeouts
            self.producer_connect_counts['no_buffers'] += no_buffers
            if (timeouts or no_buffers) and len(self.producer_connect_samples) < 32:
                self.producer_connect_samples.append(dict(id=identifier, attempts=list(attempts)))
    def transport_report(self, *, ndjson_complete, audio_complete, samples=None):
        result = []
        if samples is None:
            samples = self.transport_failure_samples
        for sample in samples:
            row = self.get(sample['id'])
            audio = row['kind'] == 'audio'
            compared = audio_complete if audio else ndjson_complete
            retained = bool(row['verified']) if row['verified'] or compared else None
            result.append(dict(sample, offered_monotonic_ns=row['offered_ns'],
                source_verifier='audio_artifact' if audio else 'session_ndjson',
                retained_source_verified=retained))
        return result
    def get(self,identifier):
        with self.lock:return self.db.execute('SELECT * FROM offers WHERE id=?',(identifier,)).fetchone()
    def offer_many(self,config,kind,indexes):
        now=time.monotonic_ns();wall=time.time_ns()
        with self._write('offer_many', time.monotonic_ns()):
            self.db.executemany('INSERT INTO offers(id,kind,idx,offered_ns,offered_wall_ns,due_ns,status,http_status,acknowledged_ns,frames) VALUES (?,?,?,?,?,?,?,?,?,?)',
                ((identifier(config,kind,index),kind,index,now,wall,now,'queued',None,None,0) for index in indexes))
        return now
    def rows(self,kind):
        # Verification happens after all writers stop. SQLite streams rows.
        yield from self.db.execute('SELECT * FROM offers WHERE kind=? ORDER BY idx',(kind,))
    def verified(self,identifier):
        with self.lock,self.db:
            changed=self.db.execute('UPDATE offers SET verified=1 WHERE id=? AND verified=0',(identifier,)).rowcount
            return bool(changed)
    def listed(self,identifier):
        with self.lock,self.db:
            return bool(self.db.execute('UPDATE offers SET listed=1 WHERE id=? AND listed=0',(identifier,)).rowcount)
    def counts(self):
        result={kind:dict(offered=0,acknowledged=0,rejected=0,queue_dropped=0,transport_unknown=0,
            injected_gap=0,cancelled=0,invalid_ack=0,verified=0) for kind in ('sweep','observation','audio')}
        mapping={'accepted':'acknowledged','rejected':'rejected','queue_full':'queue_dropped',
            'transport_unknown':'transport_unknown','injected_gap':'injected_gap',
            'cancelled':'cancelled','invalid_ack':'invalid_ack'}
        for kind,status,count in self.db.execute('SELECT kind,status,COUNT(*) FROM offers GROUP BY kind,status'):
            result[kind]['offered']+=count
            if status in mapping:result[kind][mapping[status]]+=count
        for kind,count in self.db.execute('SELECT kind,COUNT(*) FROM offers WHERE verified=1 GROUP BY kind'):
            result[kind]['verified']=count
        return result
    def gap_samples(self,maximum=32):
        return [dict(row) for row in self.db.execute('SELECT id,kind,idx,status,http_status,verified '
            'FROM offers WHERE verified=0 ORDER BY kind,idx LIMIT ?',(maximum,))]
    def audio_counts(self):
        row=self.db.execute("SELECT COALESCE(SUM(frames),0),COALESCE(SUM(CASE WHEN status='accepted' THEN frames ELSE 0 END),0),"
            "COALESCE(SUM(CASE WHEN verified=1 THEN frames ELSE 0 END),0) FROM offers WHERE kind='audio'").fetchone()
        return dict(offered_frames=row[0],acknowledged_frames=row[1],verified_frames=row[2])
    def close(self):
        self.db.execute('PRAGMA wal_checkpoint(TRUNCATE)');self.db.close()
