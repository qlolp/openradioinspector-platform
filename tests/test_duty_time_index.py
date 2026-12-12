"""Cross-version SQLite duty keys keep exact originals and indexed lookups."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from radioinspector import session_store as store


class DutyTimeIndexTests(unittest.TestCase):
    def test_legacy_indexes_replaced_without_changing_archive_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "sessions.sqlite3")
            with closing(store.SQLiteSessionStore(path)):
                pass
            with closing(sqlite3.connect(path)) as db:
                version = db.execute("PRAGMA user_version").fetchone()
                for kind in ("sweep", "observation"):
                    db.execute(f"DROP INDEX IF EXISTS ori_duty_{kind}_time_v2")
                    db.execute(f"CREATE INDEX IF NOT EXISTS ori_duty_{kind}_time_v1 "
                               f"ON {kind}s(session_id,stream_id,julianday(ended_at) DESC)")
            with closing(store.SQLiteSessionStore(path)), closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(), version)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                db.create_function("context_utc", 1, lambda t: t)
                for kind in ("sweep", "observation"):
                    indexes = {r[1] for r in db.execute(f"PRAGMA index_list({kind}s)")}
                    self.assertNotIn(f"ori_duty_{kind}_time_v1", indexes)
                    self.assertIn(f"ori_duty_{kind}_time_v2", indexes)
                    sql = f"SELECT id FROM {kind}s {store._DUTY_SCOPE} {store._DUTY_ORDER}"
                    plan = list(db.execute("EXPLAIN QUERY PLAN " + sql, ("s", "a", "", "", 1)))
                    self.assertTrue(any(f"ori_duty_{kind}_time_v2" in r[3] and "<" in r[3] for r in plan), plan)

    def test_millisecond_bucket_and_exact_cutoff(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.create_function("context_utc", 1, lambda t: store._archive_time(store.parse_time(t)))
            db.execute("CREATE TABLE samples(session_id, stream_id, id, ended_at)")
            for stamp, ms in [
                ("20:13:38Z", "000"), ("20:13:38.1Z", "100"), ("21:13:38.12+01:00", "120"),
                ("20:13:38.123999Z", "123"), ("15:13:38.999850-05:00", "999"),
            ]:
                row = db.execute(f"SELECT {store._DUTY_MS}=julianday(?) FROM (SELECT ? AS ended_at)",
                                 (f"2026-12-12T20:13:38.{ms}Z", "2026-12-12T" + stamp))
                self.assertEqual(row.fetchone(), (1,), stamp)
            db.executemany("INSERT INTO samples VALUES('s','a',?,?)", [
                ("z", "2026-12-12T20:13:38.999499Z"),
                ("a", "2026-12-12T21:13:38.999850+01:00"),
                ("b", "2026-12-12T20:13:38.999851Z"),
                ("c", "2026-12-12T20:13:39Z"),
            ])
            db.execute(f"CREATE INDEX by_time ON samples(session_id,stream_id,{store._DUTY_MS} DESC)")
            cutoff = "2026-12-12T20:13:38.999850Z"
            sql = f"SELECT id FROM samples {store._DUTY_SCOPE} {store._DUTY_ORDER}"
            self.assertEqual(db.execute(sql, ("s", "a", cutoff, cutoff, 5)).fetchall(), [("a",), ("z",)])
