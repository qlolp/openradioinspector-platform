"""Three-source replay through the public Python node and SQLite archive."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.parse import quote

from radioinspector.web.server import create_server
from radioinspector.tinysa_profile import FIRMWARE


from tests.three_source_duty_fixture import (
    RF_GRID, TARGET_HZ, TINY_GRID, duty_session, interval, receiver_sample, stamp, sweep_series,
)


class ThreeSourceDutyTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "sessions.sqlite3"
        self.start_server()

    def start_server(self):
        self.server = create_server(host="127.0.0.1", port=0, session_database=str(self.path))
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.close_server, self.server, self.thread)

    @staticmethod
    def close_server(server, thread):
        if thread.is_alive():
            server.shutdown()
            thread.join(timeout=5)
        server.server_close()

    def request(self, method, path, payload=None, expected=200):
        with closing(http.client.HTTPConnection(*self.server.server_address, timeout=5)) as connection:
            connection.request(method, "/api/v1" + path,
                               body=None if payload is None else json.dumps(payload),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            status = response.status
            document = json.loads(response.read())
        self.assertEqual(status, expected, document)
        return document["data"] if status < 400 else document["error"]

    def populate(self, plan="crosscheck", session_id="duty", *, offset=0, active=True,
                 mixed=False, readback=True, tiny_live_patch=None):
        setup = duty_session(plan, session_id)
        prefix = f"/sessions/{quote(session_id, safe='')}"
        self.request("POST", "/sessions", setup, expected=201)
        tiny, rf, ar = setup["streams"]
        rf_grid = RF_GRID if plan == "crosscheck" else [434_000_000, 434_010_000, 434_020_000]
        tiny_sources = sweep_series(tiny, TINY_GRID)
        rf_sources = sweep_series(rf, rf_grid, offset=offset, active=active)
        if mixed:
            for sample in tiny_sources:
                sample["settings"] = {
                    **sample["settings"],
                    "simulated": False,
                    "settings_source": "command_acknowledged",
                    "receive_profile": "tinysa-ultra-zs405-receive-v1",
                    "device_identity": {"info": "tinySA Ultra ZS405", "firmware": FIRMWARE},
                    "settings_readback": False,
                    "generator_output": "off",
                    "generator_output_source": "command_acknowledged",
                    "generator_output_readback": False,
                    "rbw_applied_state": "unknown",
                    "rbw_hz": 10_000,
                    "rbw_requested_hz": 10_000,
                    "measurement_qualification": {
                        "status": "supported", "verified_through_hz": 800_000_000, "reason": None,
                    },
                    **(tiny_live_patch or {}),
                }
        for series in (tiny_sources, rf_sources):
            self.request("POST", prefix + "/sweeps/batch", {"items": series}, expected=201)
        observation = receiver_sample(ar, readback=readback)
        self.request("POST", prefix + "/observations", observation, expected=201)
        return prefix, tiny_sources[-1], rf_sources[-1], observation

    def evidence(self, prefix="/sessions/duty", *, frequency_hz=TARGET_HZ, seconds=97):
        query = f"at={stamp(seconds)}"
        if frequency_hz is not None:
            query += f"&frequency_hz={frequency_hz}"
        return self.request("GET", prefix + "/duty-evidence?" + query)

    def original(self, source, *, expected=200):
        return self.request("GET", source["source_href"].removeprefix("/api/v1"), expected=expected)

    def test_duty_evidence_missing_session_uses_archive_error_contract(self):
        path = "/sessions/missing-%C3%A9"
        expected = {"code": "not_found", "message": "Запись не найдена"}
        self.assertEqual(self.request("GET", path + "/duty-evidence", expected=404), expected)
        self.assertEqual(
            self.request("GET", path + "/duty-evidence?at=" + stamp(97), expected=404),
            expected,
        )
        legacy_error = self.request("GET", path, expected=404)
        self.assertEqual(legacy_error["code"], "session_not_found")
        self.assertIn("missing-é", legacy_error["message"])

    def test_original_errors_keep_missing_and_wrong_scopes_indistinguishable(self):
        expected = {"code": "source_not_found", "message": "Запись не найдена"}
        path = "/sessions/missing-%C3%A9/streams/missing-%C3%A9/duty-source/missing-%C3%A9/missing-%C3%A9"
        self.assertEqual(self.request("GET", path, expected=404), expected)

        prefix, _, _, original = self.populate(session_id="station/%é")
        before = datetime.now(timezone.utc)
        latest = self.request("GET", prefix + "/duty-evidence")
        after = datetime.now(timezone.utc)
        as_of = datetime.fromisoformat(latest["as_of"].replace("Z", "+00:00"))
        self.assertLessEqual(before, as_of)
        self.assertLessEqual(as_of, after)
        pinned = self.evidence(prefix)
        self.assertEqual(pinned["as_of"], stamp(97))
        source = pinned["sources"][2]
        self.assertEqual(self.original(source)["id"], original["id"])
        self.assertIn("station%2F%25%C3%A9", source["source_href"])
        self.assertIn("%2Fraw", source["source_href"])
        path = source["source_href"].removeprefix("/api/v1")
        for unknown in (
            path.replace("/streams/station%2F%25%C3%A9-ar/", "/streams/missing-%C3%A9/"),
            path.replace("/observation/", "/sweep/"),
            path.replace("%2Fraw", "%252Fraw"),
            path.replace(prefix, "/sessions/missing-%C3%A9"),
        ):
            with self.subTest(path=unknown):
                self.assertEqual(self.request("GET", unknown, expected=404), expected)

    def test_three_archived_originals_survive_restart_and_support_a_candidate(self):
        prefix, tiny, rf, ar = self.populate()
        self.close_server(self.server, self.thread)
        self.start_server()

        evidence = self.evidence(prefix, frequency_hz=None)
        self.assertEqual(evidence["schema_version"], 1)
        self.assertEqual(evidence["classification"], "corroborated_candidate")
        self.assertEqual(evidence["frequency_hz"], TARGET_HZ)
        self.assertFalse(evidence["alert"])
        self.assertEqual(evidence["acquisition_timing"], {"gap_us": 0, "midpoint_spread_us": 0})
        sources = evidence["sources"]
        self.assertEqual([row["source_id"] for row in sources], ["duty-tiny-24", "duty-rf-24", "duty-ar/raw"])
        self.assertEqual([row["level"] for row in sources], [-91, -91, 7])
        self.assertEqual([row["level_unit"] for row in sources], ["dBm", "dBm", "s_meter_count"])
        self.assertEqual([row["candidate"] for row in sources], [True, True, False])
        self.assertEqual([row["smaller_is_stronger"] for row in sources], [False, False, True])
        self.assertEqual([row["simulated"] for row in sources], [True] * 3)
        self.assertEqual(sources[0]["baseline_source_ids"], [f"duty-tiny-{i:02}" for i in range(20)])
        self.assertEqual([row["excess_db"] for row in sources], [9, 9, None])
        self.assertEqual([row["bin_index"] for row in sources], [1, 1, None])
        self.assertEqual([row["step_hz"] for row in sources], [10000, 20000, None])
        self.assertEqual([row["rbw_hz"] for row in sources], [3000, 3000, None])
        for row, original in zip(sources, (tiny, rf, ar)):
            reread = self.original(row)
            self.assertEqual({key: reread[key] for key in original}, original)
        escaped = sources[-1]["source_href"]
        self.assertIn("%2F", escaped)
        self.original({"source_href": escaped.replace("/duty-ar/", "/duty-rf/")}, expected=404)

    def test_split_coverage_distinguishes_unmeasured_from_quiet(self):
        prefix, _, _, _ = self.populate("coverage_split")
        evidence = self.evidence(prefix)
        self.assertEqual(evidence["classification"], "candidate")
        self.assertFalse(evidence["alert"])
        _, rf, _ = evidence["sources"]
        self.assertEqual(rf["coverage"], "unmeasured")
        self.assertIsNone(rf["level"])
        self.assertIsNone(rf["frequency_hz"])
        self.assertEqual(self.original(rf)["frequencies_hz"], [434_000_000, 434_010_000, 434_020_000])

    def test_measured_quiet_stale_and_missing_have_distinct_meanings(self):
        prefix, _, _, _ = self.populate(active=False)
        evidence = self.evidence(prefix)
        self.assertEqual(evidence["classification"], "candidate")
        self.assertEqual(evidence["sources"][1]["coverage"], "measured")
        self.assertEqual(evidence["sources"][1]["level"], -100)
        self.assertFalse(evidence["sources"][1]["candidate"])

        evidence = self.evidence(prefix, seconds=110)
        self.assertEqual(evidence["classification"], "insufficient_evidence")
        self.assertEqual([row["quality"] for row in evidence["sources"]], ["stale", "stale", "stale"])
        self.assertEqual([row["coverage"] for row in evidence["sources"]], ["measured"] * 3)
        self.assertEqual(evidence["sources"][0]["excess_db"], 9)

        evidence = self.evidence(prefix, seconds=-1)
        self.assertEqual(evidence["classification"], "insufficient_evidence")
        self.assertEqual([row["coverage"] for row in evidence["sources"]], ["missing"] * 3)
        self.assertEqual([row["source_href"] for row in evidence["sources"]], [None] * 3)

    def test_staggered_analyzers_stay_independent_candidates(self):
        prefix, _, _, _ = self.populate(offset=-4)
        evidence = self.evidence(prefix)
        self.assertEqual(evidence["classification"], "candidate")
        self.assertEqual([row["candidate"] for row in evidence["sources"]], [True, True, False])

    def test_replay_mixing_simulation_and_physical_records_does_not_corroborate(self):
        prefix, _, _, _ = self.populate(mixed=True)
        evidence = self.evidence(prefix)
        self.assertEqual(evidence["classification"], "candidate")
        self.assertEqual([row["candidate"] for row in evidence["sources"]], [True, True, False])
        self.assertEqual([row["simulated"] for row in evidence["sources"]], [False, True, True])

    def test_tinysa_output_or_unverified_provenance_cannot_vote(self):
        invalid = (
            {"generator_output": "on", "device_mode": "output", "device_identity": {}},
            {"generator_output": "on"},
            {"device_mode": "output"},
            {"device_identity": {"info": "tinySA Ultra ZS405", "firmware": "unverified"}},
            {"scan_rx_evidence": {"device_mode": "output"}},
            {"measurement_qualification": {"status": "unverified"}},
            {"generator_output_readback": True},
            {"rbw_requested_hz": 30_000},
            {"rbw_hz": 3_000, "rbw_requested_hz": 3_000},
            {"instrument": {"device_mode": "input"}},
            {"scan_rx_evidence": {"device_mode": "input", "source": "command_acknowledged",
                                  "calculation": "max", "rbw_hz": 10_000}},
        )
        for index, metadata in enumerate(invalid):
            with self.subTest(settings=metadata):
                prefix, _, _, _ = self.populate(session_id=f"invalid-tiny-{index}",
                                                mixed=True, tiny_live_patch=metadata)
                row = self.evidence(prefix)["sources"][0]
                self.assertEqual(row["quality"], "unqualified")
                self.assertFalse(row["candidate"])
                self.assertEqual(self.original(row)["levels"], [-100, -91, -100])

    def test_receiver_readback_requires_the_saved_mode_and_firmware_to_agree(self):
        plan = duty_session()
        receiver = plan["streams"][2]
        self.request("POST", "/sessions", plan, expected=201)
        sample = {**receiver_sample(receiver), "squelch_open": True, "metadata": {
            "adapter": "ardv1-serial", "simulated": False, "observed_frequency_hz": TARGET_HZ,
            "frequency_source": "receiver_RX", "frequency_readback": True,
            "receiver_profile": "ardv1-monitor-v1", "receiver_firmware": "2504A",
            "observed_mode": "FM", "mode_source": "receiver_RX",
            "raw_receiver_status": "RX VFA RF0433.01000 ST010.00 MD0F0 LM71",
        }}
        self.request("POST", "/sessions/duty/observations", sample, expected=201)
        self.assertEqual(self.evidence()["sources"][2]["quality"], "measured")
        for index, metadata in enumerate(({"observed_mode": "AM"}, {"receiver_firmware": "unknown"})):
            new = {**sample, "id": "mismatch-" + str(index), "interval": interval(100 + index),
                   "metadata": {**sample["metadata"], **metadata}}
            self.request("POST", "/sessions/duty/observations", new, expected=201)
            row = self.evidence(seconds=101 + index)["sources"][2]
            self.assertEqual(row["quality"], "unverified_readback")
            self.assertIsNone(row["level"])
            self.assertEqual(self.original(row)["level"], 7)

    def test_rf_explorer_normal_readback_with_generator_output_stays_unqualified(self):
        plan = duty_session()
        rf = plan["streams"][1]
        grid = [433_000_000 + index * 10_000 for index in range(112)]
        rf["settings"].update(start_hz=grid[0], stop_hz=grid[-1])
        self.request("POST", "/sessions", plan, expected=201)
        spectrum = {
            "id": "rf-normal", "stream_id": rf["id"],
            "interval": interval(96), "frequencies_hz": grid, "levels": [-100] * 112, "level_unit": "dBm",
            "settings": {
                "adapter": "rf-explorer-3g-serial", "active_board": "main", "active_input": "left",
                "board_min_hz": 240_000_000, "board_max_hz": 960_000_000, "board_max_span_hz": 600_000_000,
                "start_hz": grid[0], "stop_hz": grid[-1], "step_hz": 10_000, "points": 112, "rbw_hz": 3_000,
                "amplitude_top_dbm": -5, "amplitude_bottom_dbm": -120, "offset_db": 0,
                "level_encoding": "dBm = offset_db - u8 / 2", "simulated": False,
                "receive_profile": "rf-explorer-3g-combo-standard-1.34", "device_mode": "spectrum_analyzer",
                "settings_readback": True, "settings_source": "device_readback", "timing_source": "host_frame_read",
                "device_identity": {"firmware": "01.34", "main_model": 3, "expansion_model": 5},
                "detector": "normal", "detector_code": 0, "artifact_kind": "raw_spectrum",
            },
        }
        self.request("POST", "/sessions/duty/sweeps", spectrum, expected=201)
        self.assertEqual(self.evidence()["sources"][1]["quality"], "insufficient_baseline")
        output = {**spectrum, "id": "rf-output", "interval": interval(100),
                  "settings": {**spectrum["settings"], "generator_output": "on"}}
        self.request("POST", "/sessions/duty/sweeps", output, expected=201)
        row = self.evidence(seconds=101)["sources"][1]
        self.assertEqual(row["quality"], "unqualified")
        self.assertEqual(self.original(row)["settings"]["generator_output"], "on")

    def test_unverified_receiver_retains_original_without_claiming_coverage(self):
        prefix, _, _, _ = self.populate(readback=False)
        row = self.evidence(prefix)["sources"][2]
        self.assertEqual(row["coverage"], "unmeasured")
        self.assertEqual(row["quality"], "unverified_readback")
        self.assertIsNone(row["level"])
        self.assertFalse(row["candidate"])
        self.assertEqual(self.original(row)["level"], 7)

    def test_high_cadence_can_reach_the_same_sixty_second_baseline(self):
        setup = duty_session()
        self.request("POST", "/sessions", setup, expected=201)
        tiny = setup["streams"][0]
        template = sweep_series(tiny, TINY_GRID)[0]
        sources = []
        for i in range(720):
            start = i / 10
            sources.append({**template, "id": f"rapid-{i:03}",
                            "interval": {"started_at": stamp(start), "ended_at": stamp(start + 0.02)},
                            "levels": [-100, -86 if i == 719 else -100, -100]})
        for offset in range(0, len(sources), 100):
            self.request("POST", "/sessions/duty/sweeps/batch", {"items": sources[offset:offset + 100]},
                         expected=201)
        row = self.evidence(seconds=72)["sources"][0]
        self.assertTrue(row["candidate"])
        self.assertEqual(row["source_id"], "rapid-719")
        self.assertEqual(row["baseline_source_ids"][-1], "rapid-714")
        self.assertLessEqual(len(row["baseline_source_ids"]), 65)

    def test_query_budget_failure_leaves_exact_original_and_earlier_cursor_available(self):
        setup = duty_session()
        self.request("POST", "/sessions", setup, expected=201)
        series = sweep_series(setup["streams"][0], TINY_GRID)
        large = {**series[-1], "settings": {**series[-1]["settings"], "fixture_padding": "x" * (4 * 1024 * 1024)}}
        self.request("POST", "/sessions/duty/sweeps", large, expected=201)
        error = self.request("GET", "/sessions/duty/duty-evidence?at=" + stamp(97), expected=503)
        self.assertEqual(error["code"], "archive_query_budget")
        self.assertEqual(self.evidence(seconds=96)["classification"], "insufficient_evidence")
        path = "/sessions/duty/streams/duty-tiny/duty-source/sweep/duty-tiny-24"
        self.assertEqual(self.request("GET", path)["levels"], [-100, -91, -100])

    def test_query_keeps_exact_utc_and_rejects_ambiguous_inputs(self):
        self.populate()
        path = "/sessions/duty/duty-evidence"
        for query in ("at=", "at=2026-01-01T00:00:00", "frequency_hz=1.2", "frequency_hz=20000000001",
                      "at=" + stamp(96) + "&at=" + stamp(97), "missing=1"):
            with self.subTest(query=query):
                self.request("GET", path + "?" + query, expected=400)
        before = self.evidence(seconds=96.199999)
        after = self.evidence(seconds=96.2)
        self.assertEqual(before["sources"][0]["source_id"], "duty-tiny-23")
        self.assertEqual(after["sources"][0]["source_id"], "duty-tiny-24")

    def test_invalid_duty_plans_fail_before_session_or_worker_creation(self):
        valid = duty_session()
        capabilities = self.request("GET", "/capabilities")["features"]
        self.assertTrue(capabilities["three_source_duty"])
        self.assertTrue(capabilities["duty_evidence"])
        self.assertFalse(capabilities["rf_explorer_3g_spectrum"])

        for field, value in (("duty_plan", "unknown"), ("receive_only", False), ("replay", "true")):
            with self.subTest(field=field):
                payload = deepcopy(valid)
                payload["metadata"][field] = value
                self.request("POST", "/sessions", payload, expected=400)
        payload = deepcopy(valid)
        payload["streams"][1]["settings"]["start_hz"] = 434_000_000
        payload["streams"][1]["settings"]["stop_hz"] = 434_020_000
        self.request("POST", "/sessions", payload, expected=400)
        payload = deepcopy(valid)
        payload["metadata"]["replay"] = False
        for index, stream in enumerate(payload["streams"]):
            stream["port"] = f"/dev/fixture{index}"
        error = self.request("POST", "/sessions", payload, expected=400)
        self.assertEqual(error["code"], "unsupported_adapter")
        self.assertEqual(self.request("GET", "/sessions"), [])
        self.assertTrue(all(not worker["alive"] for worker in self.request("GET", "/workers")))

        self.request("POST", "/sessions", valid, expected=201)
        self.request("POST", "/sessions/duty/start", {})
        self.request("POST", "/sessions/duty/workers/start", {}, expected=400)
        self.request("POST", "/sessions/duty/streams/duty-tiny/start", {}, expected=400)
        workers = self.request("GET", "/workers")
        self.assertEqual(len(workers), 3)
        self.assertTrue(all(not worker["alive"] for worker in workers))

    def test_ordinary_single_and_pair_sessions_keep_the_existing_entry_point(self):
        for stream_count in (1, 2):
            payload = duty_session(session_id=f"ordinary-{stream_count}")
            payload.pop("metadata")
            payload["streams"].pop(1)
            payload["streams"] = payload["streams"][:stream_count]
            data = self.request("POST", "/sessions", payload, expected=201)
            self.assertEqual(len(data["streams"]), stream_count)
            self.request("POST", f"/sessions/{data['id']}/start", {})
