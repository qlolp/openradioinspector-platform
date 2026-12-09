"""Regression tests for archive observation-limits fail-closed hardening and edge cases."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import (
    archive_baseline,
    baseline_export,
    candidate_dossier,
    dossier_export,
    journal_export,
    mask_export,
    mask_period,
    occupancy_export,
    period_conclusion,
    relative_period,
    session_journal,
)
from radioinspector.archive_reader import DAMAGED_EVENT, DAMAGED_SWEEP, UNSCHEDULED, ArchiveReader
from radioinspector.contracts import DeviceStream, MonitoringSession, SessionEvent, Sweep, TimeInterval, format_time
from radioinspector.report_text import MAX_SHOWN_ID_CHARS, decimal_text, shown
from radioinspector.session_store import SQLiteSessionStore
from radioinspector.spectral_mask import MAX_MASK_BYTES

BASE = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
GRID = (100_000_000, 100_100_000, 100_200_000)
OTHER_GRID = (433_920_000, 433_930_000, 433_940_000)
MASK = {
    "format": "openradioinspector-spectral-mask",
    "format_version": 1,
    "name": "Маска проверки",
    "frequency_unit": "Hz",
    "level_unit": "dBm",
    "interpolation": "linear_dbm",
    "vertices": [
        {"frequency_hz": 100_000_000, "limit_dbm": -80.0},
        {"frequency_hz": 434_000_000, "limit_dbm": -80.0},
    ],
}


def _utc(seconds: float) -> datetime:
    return BASE + timedelta(microseconds=round(seconds * 1_000_000))


def _make_sweep(
    idx: int,
    start_s: float,
    end_s: float,
    levels=(-95.0, -70.0, -96.0),
    *,
    grid=GRID,
    session_id="session",
    stream_id="stream",
    settings=None,
) -> Sweep:
    return Sweep(
        id=f"sweep-{idx:03d}",
        session_id=session_id,
        stream_id=stream_id,
        interval=TimeInterval(started_at=_utc(start_s), ended_at=_utc(end_s)),
        frequencies_hz=tuple(grid),
        levels=tuple(levels),
        level_unit="dBm",
        settings=settings if settings is not None else {"adapter": "simulator", "rbw_hz": 10_000, "sequence": idx},
    )


def _item_from_sweep(sw: Sweep) -> dict:
    import hashlib

    return {
        "id": sw.id,
        "session_id": sw.session_id,
        "stream_id": sw.stream_id,
        "interval": {"started_at": format_time(sw.interval.started_at), "ended_at": format_time(sw.interval.ended_at)},
        "frequencies_hz": list(sw.frequencies_hz),
        "levels": list(sw.levels),
        "level_unit": sw.level_unit,
        "settings": dict(sw.settings),
        "sha256": hashlib.sha256(sw.id.encode("utf-8")).digest(),
    }


class ArchiveObservationHardeningTests(unittest.TestCase):
    def _create_archive(self, root: Path, sweeps: list[Sweep], extra_events: list[SessionEvent] = ()) -> tuple[Path, SQLiteSessionStore]:
        db_path = root / "archive.sqlite"
        store = SQLiteSessionStore(str(db_path))
        self.addCleanup(store.close)
        store.save_session(
            MonitoringSession(
                name="Тест",
                id="session",
                streams=(
                    DeviceStream(
                        session_id="session",
                        device="tinySA Ultra",
                        role="spectrum_analyzer",
                        level_unit="dBm",
                        id="stream",
                    ),
                ),
            )
        )
        store.append_event(SessionEvent(1, "session.created", BASE, "session", {"session": {"id": "session"}}))
        store.append_event(SessionEvent(2, "session.started", BASE, "session", {"session": {"id": "session"}}))
        events = [
            SessionEvent(idx + 3, "sweep.received", sw.interval.started_at, "session", {"sweep_id": sw.id})
            for idx, sw in enumerate(sweeps)
        ]
        store.record_sweeps(sweeps, events=events)
        for ev in extra_events:
            store.append_event(ev)
        return db_path, store

    def test_straddling_until_sweep_clamps_after_seconds_and_omits_false_edge_disclaimer(self):
        # Sweep [1.0s, 1.5s] starts before until=1.2s and finishes 0.3s after until.
        items = [_item_from_sweep(_make_sweep(0, 0.0, 0.5)), _item_from_sweep(_make_sweep(1, 1.0, 1.5))]
        until = format_time(_utc(1.2))

        concl = period_conclusion.build_period(items, -80.0, [1.0], until=until, boundary=2)
        self.assertEqual(concl["conditions"]["after_seconds"], 0.0)
        self.assertNotIn("period_edges", [e["code"] for e in concl["not_established"]])
        self.assertNotIn("-0.3", period_conclusion.render_period(concl))

        doss = candidate_dossier.build_dossier(items, 100_100_000, -80.0, until=until, boundary=2)
        self.assertEqual(doss["conditions"]["after_seconds"], 0.0)
        self.assertNotIn("period_edges", [e["code"] for e in doss["not_established"]])

        rel = relative_period.build_relative(items, window_points=3, margin_db=6.0, until=until, boundary=2)
        self.assertEqual(rel["conditions"]["after_seconds"], 0.0)
        self.assertNotIn("period_edges", [e["code"] for e in rel["not_established"]])

        msk = mask_period.build_mask(items, MASK, until=until, boundary=2)
        self.assertEqual(msk["conditions"]["after_seconds"], 0.0)
        self.assertNotIn("period_edges", [e["code"] for e in msk["not_established"]])

        obs_items = [_item_from_sweep(_make_sweep(2, 1.2, 1.7))]
        diff = archive_baseline.build_difference(
            items, obs_items, 6.0, baseline_until=until, start=until, until=format_time(_utc(1.4)), boundary=3,
        )
        self.assertEqual(diff["conditions"]["baseline"]["after_seconds"], 0.0)
        self.assertEqual(diff["conditions"]["after_seconds"], 0.0)
        self.assertEqual(diff["conditions"]["between_seconds"], -0.3)
        codes = [e["code"] for e in diff["not_established"]]
        self.assertNotIn("baseline_edges", codes)
        self.assertNotIn("period_edges", codes)
        rendered_diff = archive_baseline.render_difference(diff)
        self.assertIn("за 0.3 с до конца последнего свипа эталона", rendered_diff)
        self.assertNotIn("через -0.3", rendered_diff)

    def test_overlapping_sweeps_track_maximum_ended_at_and_keep_shares_within_unit_interval(self):
        # First sweep [0.0s, 10.0s] on GRID outlasts second sweep [1.0s, 2.0s] on OTHER_GRID.
        items = [
            _item_from_sweep(_make_sweep(0, 0.0, 10.0, grid=GRID)),
            _item_from_sweep(_make_sweep(1, 1.0, 2.0, grid=OTHER_GRID)),
        ]
        concl = period_conclusion.build_period(items, -80.0, [1.0], boundary=2)
        self.assertEqual(concl["conditions"]["ended_at"], format_time(_utc(10.0)))
        self.assertEqual(concl["conditions"]["duration_seconds"], 10.0)
        self.assertEqual(concl["runs"][0]["period_share"], 1.0)
        self.assertEqual(concl["runs"][1]["period_share"], 0.1)

        same_grid_items = [
            _item_from_sweep(_make_sweep(0, 0.0, 10.0, grid=GRID)),
            _item_from_sweep(_make_sweep(1, 1.0, 2.0, grid=GRID)),
        ]
        doss = candidate_dossier.build_dossier(same_grid_items, 100_100_000, -80.0, boundary=2)
        self.assertEqual(doss["conditions"]["duration_seconds"], 10.0)
        self.assertEqual(doss["episodes"]["total_seconds"], 10.0)
        self.assertEqual(doss["episodes"]["share"], 1.0)

    def test_extreme_finite_floats_never_overflow_median_or_emit_inf_into_reports(self):
        base_items = [
            _item_from_sweep(_make_sweep(0, 0.0, 0.5, levels=(-1e308, -90.0, -90.0))),
            _item_from_sweep(_make_sweep(1, 1.0, 1.5, levels=(-1e308, -90.0, -90.0))),
        ]
        quiet_obs = [_item_from_sweep(_make_sweep(2, 2.0, 2.5, levels=(-1e308, -80.0, -90.0)))]
        diff = archive_baseline.build_difference(
            base_items, quiet_obs, 6.0, baseline_until=format_time(_utc(2.0)), boundary=3,
        )
        self.assertEqual(diff["runs"][0]["baseline_levels"][0], -1e308)
        self.assertNotIn("inf", archive_baseline.render_difference(diff).lower())

        overflow_obs = [_item_from_sweep(_make_sweep(2, 2.0, 2.5, levels=(1e308, -80.0, -90.0)))]
        with self.assertRaisesRegex(ValueError, "конечный числовой диапазон"):
            archive_baseline.build_difference(
                base_items, overflow_obs, 6.0, baseline_until=format_time(_utc(2.0)), boundary=3,
            )

        loud_items = [
            _item_from_sweep(_make_sweep(0, 0.0, 0.5, levels=(-90.0, 1e308, -90.0))),
            _item_from_sweep(_make_sweep(1, 1.0, 1.5, levels=(-90.0, 1e308, -90.0))),
        ]
        doss = candidate_dossier.build_dossier(loud_items, 100_100_000, -80.0, boundary=2)
        self.assertEqual(doss["levels"]["median"], 1e308)
        self.assertNotIn("inf", candidate_dossier.render_dossier(doss).lower())

        self.assertEqual(decimal_text(-0.0), "0")
        with self.assertRaisesRegex(ValueError, "конечным"):
            decimal_text(float("inf"))

    def test_journal_and_settings_fail_closed_on_null_payload_surrogates_and_control_chars(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sweeps = [_make_sweep(0, 0.0, 0.5), _make_sweep(1, 1.0, 1.5)]
            extra = [
                SessionEvent(10, "custom.event\nFAKE LINE\x1b[31m", _utc(0.6), "session", {"note": "x"}),
                SessionEvent(11, "device.state", _utc(0.8), "session", {"stream_id": "stream", "state": "ready"}),
            ]
            db_path, store = self._create_archive(root, sweeps, extra)
            try:
                # Control chars and newlines in custom event_type are sanitized by plain_text.
                text = journal_export.export_text(str(db_path), session_id="session")
                self.assertNotIn("\x1b", text)
                self.assertNotIn("\nFAKE LINE", text)
                self.assertIn("\\x0aFAKE LINE\\x1b[31m — 1", text)

                # NULL payload_json on a lifecycle event in an unconstrained/forged archive fails closed with DAMAGED_EVENT.
                import sqlite3
                forged_db = root / "forged_null_event.sqlite"
                with closing(sqlite3.connect(forged_db)) as forged, forged:
                    forged.executescript(
                        """
                        CREATE TABLE sessions (id TEXT PRIMARY KEY);
                        INSERT INTO sessions VALUES ('session');
                        CREATE TABLE sweeps (
                            id TEXT, session_id TEXT, stream_id TEXT, started_at TEXT, ended_at TEXT,
                            frequencies_json TEXT, levels_json TEXT, level_unit TEXT, settings_json TEXT
                        );
                        CREATE TABLE sweep_ingestion (sequence INTEGER PRIMARY KEY, sweep_id TEXT, session_id TEXT, stream_id TEXT);
                        CREATE TABLE events (sequence INTEGER, event_type TEXT, occurred_at TEXT, session_id TEXT, payload_json TEXT);
                        INSERT INTO events VALUES (11, 'device.state', '2026-12-07T08:00:00.800000Z', 'session', NULL);
                        """
                    )
                with self.assertRaises(ValueError) as caught:
                    journal_export.from_archive(str(forged_db), session_id="session")
                self.assertEqual(str(caught.exception), DAMAGED_EVENT.format(sequence=11))

                # Lone UTF-16 surrogate in lifecycle payload_json must fail closed with DAMAGED_EVENT.
                with store._connection:
                    store._connection.execute(
                        "UPDATE events SET payload_json = ? WHERE sequence = 11",
                        ('{"stream_id":"stream","state":"\\ud800"}',),
                    )
                with self.assertRaises(ValueError) as caught:
                    journal_export.from_archive(str(db_path), session_id="session")
                self.assertEqual(str(caught.exception), DAMAGED_EVENT.format(sequence=11))

                # Restore valid event, test lone surrogate in sweep settings_json fails closed in Russian.
                with store._connection:
                    store._connection.execute(
                        "UPDATE events SET payload_json = ? WHERE sequence = 11",
                        ('{"stream_id":"stream","state":"ready"}',),
                    )
                    store._connection.execute(
                        "UPDATE sweeps SET settings_json = ? WHERE id = 'sweep-000'",
                        ('{"adapter":"\\ud800","rbw_hz":10000}',),
                    )
                with self.assertRaisesRegex(ValueError, 'Настройки свипа "sweep-000" в архиве некорректны'):
                    with ArchiveReader(db_path) as reader:
                        period_conclusion.build_period(
                            reader.period("session", boundary=reader.boundary("session")), -80.0, [1.0], boundary=2,
                        )
            finally:
                store.close()

    def test_artifact_boolean_trap_overflow_gap_bounded_mask_and_archive_integrity(self):
        with self.assertRaisesRegex(ValueError, "Порог разрыва должен быть числом больше нуля"):
            session_journal.gap_microseconds(10 ** 400)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sweeps = [_make_sweep(0, 0.0, 0.5), _make_sweep(1, 1.0, 1.5)]
            db_path, store = self._create_archive(root, sweeps)
            try:
                # Boolean threshold_dbm=True in dossier artifact must raise DAMAGED, not option error.
                dossier_raw = json.loads(
                    dossier_export.export_json(
                        str(db_path), session_id="session", frequency_hz=100_100_000, threshold_dbm=-80.0,
                    )
                )
                dossier_raw["data"]["threshold_dbm"] = True
                with self.assertRaises(ValueError) as caught:
                    dossier_export.from_archive(str(db_path), artifact=json.dumps(dossier_raw).encode("utf-8"))
                self.assertEqual(str(caught.exception), dossier_export.DAMAGED)

                # Huge integer max_gap_seconds in journal and dossier artifacts must raise DAMAGED, not OverflowError.
                dossier_huge_gap = json.loads(
                    dossier_export.export_json(
                        str(db_path), session_id="session", frequency_hz=100_100_000, threshold_dbm=-80.0,
                    )
                )
                dossier_huge_gap["data"]["max_gap_seconds"] = 10 ** 400
                with self.assertRaises(ValueError) as caught:
                    dossier_export.from_archive(str(db_path), artifact=json.dumps(dossier_huge_gap).encode("utf-8"))
                self.assertEqual(str(caught.exception), dossier_export.DAMAGED)

                journal_raw = json.loads(journal_export.export_json(str(db_path), session_id="session"))
                for bad_gap in (10 ** 400, 1e-9, True):
                    tampered = json.loads(json.dumps(journal_raw))
                    tampered["data"]["max_gap_seconds"] = bad_gap
                    with self.assertRaises(ValueError) as caught:
                        journal_export.from_archive(str(db_path), artifact=json.dumps(tampered).encode("utf-8"))
                    self.assertEqual(str(caught.exception), journal_export.DAMAGED)

                # Bounded mask read rejects oversized file cleanly.
                huge_mask = root / "huge-mask.json"
                huge_mask.write_bytes(b" " * (MAX_MASK_BYTES + 100))
                with self.assertRaisesRegex(ValueError, "Файл маски превышает 65 536 байт"):
                    mask_export.read_mask(huge_mask)

                # Cross-stream mismatch between sweeps and sweep_ingestion fails closed with UNSCHEDULED.
                store._connection.execute("PRAGMA foreign_keys = OFF")
                with store._connection:
                    store._connection.execute("UPDATE sweep_ingestion SET stream_id = 'other' WHERE sweep_id = 'sweep-000'")
                with ArchiveReader(db_path) as reader, self.assertRaises(ValueError) as caught:
                    list(reader.period("session", boundary=reader.boundary("session")))
                self.assertEqual(str(caught.exception), UNSCHEDULED)
            finally:
                store.close()

        # Control-char heavy identifier stays bounded in shown().
        escaped_id = shown("\x01" * 60)
        self.assertLessEqual(len(escaped_id), MAX_SHOWN_ID_CHARS + 16)

    def test_occupancy_export_refuses_existing_target_with_russian_message(self):
        from radioinspector.sweep_context import calculate_sweep_context
        from radioinspector.sweep_occupancy import summarize_occupancy

        sw0 = _make_sweep(0, 0.0, 0.5)
        ctx = calculate_sweep_context("session", sw0, [], [], before=0, after=0)
        occ = dict(ctx, occupancy=summarize_occupancy(ctx, -80.0))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inp = root / "occ.json"
            out = root / "existing.csv"
            inp.write_text(
                json.dumps({"format": "openradioinspector-sweep-occupancy", "format_version": 1, "data": occ}),
                encoding="utf-8",
            )
            out.write_text("kept", encoding="utf-8")
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                rc = occupancy_export.main([str(inp), "--output", str(out)])
            self.assertEqual(rc, 2)
            self.assertIn(f"Не записываю: {out} уже существует", stderr.getvalue())
            self.assertEqual(out.read_text(encoding="utf-8"), "kept")


if __name__ == "__main__":
    unittest.main()
