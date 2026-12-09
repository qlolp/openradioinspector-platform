"""Export of the threshold events of a recorded window: synthetic data only, no hardware."""
import csv
import hashlib
import io
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from radioinspector import event_export
from radioinspector.contracts import Sweep
from radioinspector.event_export import COLUMNS, FORMAT, export_csv, export_json, load_events, main
from radioinspector.intercept_export import FORMAT as INTERCEPT_FORMAT, OCCUPANCY_FORMAT, load_window
from radioinspector.occupancy_export import MAX_MESSAGE_CHARS
from radioinspector.pilot_export import FORMAT as PILOT_FORMAT, export_json as pilot_artifact
from radioinspector.pilot_metrics import list_events, score_pilot
from radioinspector.sweep_context import calculate_sweep_context
from radioinspector.sweep_intercept import summarize_intercept
from tests.test_pilot_metrics import (
    PILOT_LEVELS, PILOT_ROWS, at, encode, fixture_carrier, fixture_envelope, protocol, recording, rewritten,
    transmission,
)

THRESHOLD = -80
INTERVALS = [((0, 0), (0, 500)), ((2, 0), (2, 250)), ((3, 0), (4, 0)), ((6, 0), (6, 500))]
# By hand, the same recording as the pilot tests: a carrier on the first bin in all four sweeps, the packet
# B seen by the second sweep, the burst D seen by the third, and a sample on 100.1 MHz nobody transmitted.
PILOT_EVENTS = [
    {"sweep_id": "sweep-1", "offset": 0, "interval": {"started_at": at(0, 0), "ended_at": at(0, 500)},
     "bin_index": 0, "frequency_hz": 100_000_000, "level_dbm": -60.0, "explained_by": ["A"], "control_of": []},
    {"sweep_id": "sweep-2", "offset": 1, "interval": {"started_at": at(2, 0), "ended_at": at(2, 250)},
     "bin_index": 0, "frequency_hz": 100_000_000, "level_dbm": -60.0, "explained_by": ["A"], "control_of": []},
    {"sweep_id": "sweep-2", "offset": 1, "interval": {"started_at": at(2, 0), "ended_at": at(2, 250)},
     "bin_index": 2, "frequency_hz": 100_200_000, "level_dbm": -70.0, "explained_by": ["B"], "control_of": []},
    {"sweep_id": "sweep-3", "offset": 2, "interval": {"started_at": at(3, 0), "ended_at": at(4, 0)},
     "bin_index": 0, "frequency_hz": 100_000_000, "level_dbm": -60.0, "explained_by": ["A"], "control_of": []},
    {"sweep_id": "sweep-3", "offset": 2, "interval": {"started_at": at(3, 0), "ended_at": at(4, 0)},
     "bin_index": 2, "frequency_hz": 100_200_000, "level_dbm": -70.0, "explained_by": ["D"], "control_of": []},
    {"sweep_id": "sweep-4", "offset": 3, "interval": {"started_at": at(6, 0), "ended_at": at(6, 500)},
     "bin_index": 0, "frequency_hz": 100_000_000, "level_dbm": -60.0, "explained_by": ["A"], "control_of": []},
    {"sweep_id": "sweep-4", "offset": 3, "interval": {"started_at": at(6, 0), "ended_at": at(6, 500)},
     "bin_index": 1, "frequency_hz": 100_100_000, "level_dbm": -75.0, "explained_by": [], "control_of": []},
]
PILOT_SUMMARY = {"events": 7, "samples": 12, "above_fraction": 7 / 12, "sweeps_with_events": 4,
                 "explained": 6, "unexplained": 1, "on_controls": 0}
SILENT_ON_THE_FOURTH_SWEEP = transmission("S", "negative", (6, 0), (6, 500), 100_100_000, emitting=False)


def unexplained(event):
    return {key: value for key, value in event.items() if key not in ("explained_by", "control_of")}


def without_protocol(summary):
    return dict(summary, explained=None, unexplained=None, on_controls=None)


class EventListingTests(unittest.TestCase):
    def setUp(self):
        _, self.window = recording()

    def test_events_match_the_hand_calculation(self):
        listed = list_events(self.window, {"transmissions": PILOT_ROWS}, THRESHOLD)
        self.assertEqual(listed, {"events": PILOT_EVENTS, "summary": PILOT_SUMMARY})

    def test_a_sample_equal_to_the_threshold_is_not_an_event(self):
        window = recording([((0, 0), (0, 500))], [[-80, -79, -81]])[1]
        listed = list_events(window, None, THRESHOLD)
        self.assertEqual([(event["bin_index"], event["level_dbm"]) for event in listed["events"]], [(1, -79)])
        self.assertEqual(listed["summary"], {"events": 1, "samples": 3, "above_fraction": 1 / 3, "sweeps_with_events": 1,
                                             "explained": None, "unexplained": None, "on_controls": None})
        # A window where nothing is above the threshold gives no events and no error.
        empty = list_events(recording([((0, 0), (0, 500))], [[-90, -90, -90]])[1], None, THRESHOLD)
        self.assertEqual((empty["events"], empty["summary"]["events"], empty["summary"]["sweeps_with_events"]), ([], 0, 0))

    def test_an_event_on_an_object_that_does_not_emit(self):
        # The sample of 100.1 MHz in the fourth sweep falls on the silent object: explained by nothing, on a control.
        last = list_events(self.window, {"transmissions": [SILENT_ON_THE_FOURTH_SWEEP]}, THRESHOLD)["events"][-1]
        self.assertEqual((last["explained_by"], last["control_of"]), ([], ["S"]))
        # A control under an explained sample does not count: the carrier is explained by A, with S under it.
        under = transmission("S2", "negative", (0, 0), (6, 500), 100_000_000, emitting=False)
        listed = list_events(self.window, {"transmissions": [PILOT_ROWS[0], SILENT_ON_THE_FOURTH_SWEEP, under]}, THRESHOLD)
        self.assertEqual(listed["events"][0]["explained_by"], ["A"])
        self.assertEqual(listed["events"][0]["control_of"], ["S2"])
        self.assertEqual([listed["summary"][key] for key in ("explained", "unexplained", "on_controls")], [4, 3, 1])

    def test_transmissions_sharing_a_sweep_explain_the_sample_together(self):
        # The packet B ends at 2.2 s and the next one begins at 2.21 s, both inside the sweep 2.0–2.25 s: its
        # one sample is explained by both, in the order of the protocol. A packet between the sweeps explains nothing.
        rows = [PILOT_ROWS[0], PILOT_ROWS[1], transmission("B2", "short_packet", (2, 210), (2, 240), 100_200_000),
                PILOT_ROWS[2]]
        listed = list_events(self.window, {"transmissions": rows}, THRESHOLD)
        self.assertEqual(listed["events"][2]["explained_by"], ["B", "B2"])
        # The carrier explains four samples, the packet and its neighbour the fifth; the burst D is not in this
        # protocol, so its sample and the one nobody transmitted stand unexplained.
        self.assertEqual((listed["summary"]["explained"], listed["summary"]["unexplained"]), (5, 2))
        self.assertEqual([event["sweep_id"] for event in listed["events"]],
                         ["sweep-1", "sweep-2", "sweep-2", "sweep-3", "sweep-3", "sweep-4", "sweep-4"])

    def test_a_repeated_grid_frequency_is_observed_by_each_of_its_bins(self):
        grid = [100_000_000, 100_000_000, 100_200_000]
        window = recording(INTERVALS[:2], [[-90, -90, -90], [-90, -70, -70]], grid)[1]
        listed = list_events(window, {"transmissions": [transmission("R", "repeat", (2, 100), (2, 200), 100_000_000)]},
                             THRESHOLD)
        self.assertEqual([(event["bin_index"], event["frequency_hz"], event["explained_by"]) for event in listed["events"]],
                         [(1, 100_000_000, ["R"]), (2, 100_200_000, [])])

    def test_without_a_protocol_nothing_is_explained(self):
        listed = list_events(self.window, None, THRESHOLD)
        self.assertEqual(listed["events"], [unexplained(event) for event in PILOT_EVENTS])
        self.assertEqual(listed["summary"], without_protocol(PILOT_SUMMARY))

    def test_the_events_agree_with_the_alerts_of_the_pilot(self):
        # Every count of the events is the count of the pilot report of the same recording and protocol.
        silent = transmission("S", "negative", (6, 0), (6, 500), 100_100_000, emitting=False)
        legitimate = transmission("AP", "legitimate", (0, 0), (6, 500), 100_100_000)
        seen_by_nobody = transmission("X", "packet", (0, 100), (0, 200), 100_200_000)
        protocols = [[seen_by_nobody], [silent], PILOT_ROWS, [*PILOT_ROWS, silent, legitimate],
                     [dict(PILOT_ROWS[1], group="T"), dict(PILOT_ROWS[3], group="T")]]
        spread = random.Random(7)
        for number in range(24):
            levels = [[spread.choice([-100, -90, -85, -80, -75, -70, -60]) for _ in range(3)] for _ in range(4)]
            rows = protocols[number % len(protocols)]
            data = {"transmissions": rows}
            window = recording(INTERVALS, levels)[1]
            listed, result = list_events(window, data, THRESHOLD), score_pilot(window, data, THRESHOLD)
            self.assertEqual(listed["summary"]["events"], result["alerts"]["above_threshold"], levels)
            self.assertEqual(listed["summary"]["explained"], result["alerts"]["explained"], levels)
            self.assertEqual(listed["summary"]["unexplained"], result["alerts"]["false"], levels)
            self.assertEqual(listed["summary"]["on_controls"], result["negative_controls"]["events"], levels)

    def test_the_protocol_is_checked_the_way_the_pilot_checks_it(self):
        early = transmission("E", "packet", (-1, 0), (0, 100), 100_000_000)
        with self.assertRaises(ValueError) as caught:
            list_events(self.window, {"transmissions": [early]}, THRESHOLD)
        self.assertEqual(str(caught.exception), "Объект протокола вне периода записи: вне записи его увидеть не могли")
        rows = [dict(PILOT_ROWS[2], group="T"), dict(PILOT_ROWS[3], group="T")]
        with self.assertRaisesRegex(ValueError, "Скачки одной группы не должны пересекаться по времени"):
            list_events(self.window, {"transmissions": rows}, THRESHOLD)
        with self.assertRaisesRegex(ValueError, "transmissions должен быть списком"):
            list_events(self.window, {"transmissions": []}, THRESHOLD)

    def test_a_threshold_and_a_recording_are_needed(self):
        with self.assertRaisesRegex(ValueError, "Для событий по порогу нужен порог dBm"):
            list_events(self.window, None, None)
        for threshold in (float("nan"), float("inf"), "-80", True):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError) as caught:
                list_events(self.window, None, threshold)
            self.assertEqual(str(caught.exception), "Порог должен быть конечным числом dBm")
        with self.assertRaisesRegex(ValueError, "Запись пустая: метрики пилота не считаются"):
            list_events(dict(self.window, items=[]), None, THRESHOLD)

    def test_the_events_share_no_mutable_object_with_the_window(self):
        window = recording()[1]
        listed = list_events(window, {"transmissions": PILOT_ROWS}, THRESHOLD)
        snapshot = json.loads(encode(listed))
        window["items"][0]["interval"]["started_at"] = "2000-01-01T00:00:00Z"
        window["items"][0]["levels"].clear()
        self.assertEqual(json.loads(encode(listed)), snapshot)


class EventLoadTests(unittest.TestCase):
    def setUp(self):
        self.recording, self.data = recording()
        self.protocol = protocol(*PILOT_ROWS)
        self.occupancy = encode({"format": OCCUPANCY_FORMAT, "format_version": 1,
                                 "data": fixture_envelope("sweep-occupancy-v1.json")})

    def rows(self, text):
        """The CSV read back the way a spreadsheet reads it: one list of cells per line."""
        self.assertTrue(text.endswith("\r\n"))
        self.assertNotIn("\n", text.replace("\r\n", ""))
        return list(csv.reader(io.StringIO(text)))

    def test_artifact_round_trip(self):
        artifact = export_json(self.recording, self.protocol, None, THRESHOLD)
        data = json.loads(artifact)["data"]
        self.assertEqual(list(data), ["window", "threshold_dbm", "protocol", "events", "summary"])
        self.assertEqual((data["window"], data["protocol"], data["threshold_dbm"]),
                         (load_window(self.recording), {"transmissions": PILOT_ROWS}, -80.0))
        self.assertEqual((data["events"], data["summary"]), (PILOT_EVENTS, PILOT_SUMMARY))
        self.assertEqual(export_json(artifact), artifact)
        self.assertEqual(load_events(artifact), data)
        self.assertEqual(load_events(self.recording, self.protocol, None, THRESHOLD), data)
        # The CSV of the artifact is the CSV of the recording; only the hash of the input differs.
        from_recording = self.rows(export_csv(self.recording, self.protocol, None, THRESHOLD))
        from_artifact = self.rows(export_csv(artifact))
        self.assertEqual([row[2:] for row in from_artifact], [row[2:] for row in from_recording])
        self.assertEqual(from_artifact[1][1], hashlib.sha256(artifact).hexdigest())

    def test_the_csv_opens_with_one_row_per_event(self):
        text = export_csv(self.recording, self.protocol, None, THRESHOLD)
        rows = self.rows(text)
        self.assertEqual(rows[0], list(COLUMNS))
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[1], ["1", hashlib.sha256(self.recording).hexdigest(), '"session"', '"s"', '"sweep-1"',
                                   "2026-11-08T00:00:00Z", "2026-11-08T00:00:06.500000Z", "-80.0", '"sweep-1"', "0",
                                   "2026-11-08T00:00:00Z", "2026-11-08T00:00:00.500000Z", "0", "100000000", "-60.0",
                                   '["A"]', "[]"])
        self.assertIn('"""session""","""s""","""sweep-1"""', text)
        self.assertEqual((rows[-1][12:]), (["1", "100100000", "-75.0", "[]", "[]"]))
        # An identifier a spreadsheet would read as a formula comes as a JSON string, quoted twice over.
        formula = rewritten(self.recording, lambda value: value["data"].update(session_id="=1+1"))
        cell = self.rows(export_csv(formula, self.protocol, None, THRESHOLD))[1][2]
        self.assertEqual((cell, cell.startswith("=")), ('"=1+1"', False))
        # Without a protocol the columns of the explanation say unknown.
        plain = self.rows(export_csv(self.recording, None, None, THRESHOLD))
        self.assertEqual((len(plain), plain[1][-2:]), (8, ["unknown", "unknown"]))

    def test_recorded_events_are_verified_by_recomputation(self):
        artifact = export_json(self.recording, self.protocol, None, THRESHOLD)

        def level(value):
            value["data"]["events"][6]["level_dbm"] = -70

        def explained(value):
            value["data"]["events"][6]["explained_by"] = ["A"]

        def dropped(value):
            value["data"]["events"].pop(0)

        def added(value):
            value["data"]["events"].append(dict(value["data"]["events"][0]))

        def control(value):
            value["data"]["events"][6]["control_of"] = ["N"]

        def count(value):
            value["data"]["summary"]["events"] = 6

        def share(value):
            value["data"]["summary"]["above_fraction"] = 0.5

        def threshold(value):
            value["data"]["threshold_dbm"] = -75

        def protocol_row(value):
            # A valid protocol, and another one: the events no longer follow from it.
            value["data"]["protocol"]["transmissions"].pop(3)

        def no_protocol(value):
            # The events still carry what explained them.
            value["data"]["protocol"] = None

        changes = (("level", level), ("explained", explained), ("dropped", dropped), ("added", added),
                   ("control", control), ("count", count), ("share", share), ("threshold", threshold),
                   ("protocol row", protocol_row), ("protocol removed", no_protocol))
        for name, mutate in changes:
            with self.subTest(case=name):
                for reader in (load_events, export_csv, export_json):
                    with self.assertRaises(ValueError) as caught:
                        reader(rewritten(artifact, mutate))
                    self.assertEqual(str(caught.exception), "Записанные события не совпадают с пересчитанными")

        def unseen(value):
            # An object the recording could not see: refused by the listing before any comparison.
            value["data"]["protocol"]["transmissions"][0]["ended_at"] = at(7, 0)

        with self.assertRaises(ValueError) as caught:
            load_events(rewritten(artifact, unseen))
        self.assertEqual(str(caught.exception), "Объект протокола вне периода записи: вне записи его увидеть не могли")

        def shape(value):
            del value["data"]["summary"]

        with self.assertRaisesRegex(ValueError, "Некорректный артефакт событий"):
            load_events(rewritten(artifact, shape))
        # A whole number where the recomputation gives a float is the same number.
        whole = rewritten(artifact, lambda value: value["data"]["summary"].update(events=7))
        self.assertEqual(load_events(whole)["summary"], PILOT_SUMMARY)

    def test_the_order_of_recorded_keys_does_not_matter(self):
        artifact = export_json(self.recording, self.protocol, None, THRESHOLD)
        reordered = json.dumps(json.loads(artifact), ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.assertEqual(load_events(reordered), json.loads(artifact)["data"])

    def test_an_events_artifact_without_a_protocol(self):
        artifact = export_json(self.recording, None, None, THRESHOLD)
        data = json.loads(artifact)["data"]
        self.assertIsNone(data["protocol"])
        self.assertEqual((data["events"], data["summary"]),
                         ([unexplained(event) for event in PILOT_EVENTS], without_protocol(PILOT_SUMMARY)))
        self.assertEqual(export_json(artifact), artifact)
        self.assertEqual(load_events(artifact), data)
        # A protocol written into the artifact does not explain the events recorded without it.
        with_protocol = rewritten(artifact, lambda value: value["data"].update(protocol={"transmissions": PILOT_ROWS}))
        with self.assertRaisesRegex(ValueError, "Записанные события не совпадают с пересчитанными"):
            load_events(with_protocol)

    def test_options_are_refused_when_the_artifact_carries_them(self):
        artifact = export_json(self.recording, self.protocol, None, THRESHOLD)
        pilot = pilot_artifact(self.recording, self.protocol, None, THRESHOLD)
        refusal = "Артефакт событий уже содержит протокол, длительности и порог, повторно их задавать не нужно"
        cases = [
            (artifact, self.protocol, None, None, refusal),
            (artifact, None, [1.0], None, refusal),
            (artifact, None, None, -75, refusal),
            (pilot, self.protocol, None, None,
             "Артефакт результата уже содержит протокол, длительности и порог, повторно их задавать не нужно"),
            (self.recording, None, None, None, "Для событий по порогу нужен порог dBm"),
            # The same refusal with a protocol, not the one of the pilot.
            (self.recording, self.protocol, None, None, "Для событий по порогу нужен порог dBm"),
            (self.occupancy, None, None, None, "Для экспорта занятости укажите длительности передачи"),
            (self.occupancy, protocol(fixture_carrier(fixture_envelope("sweep-occupancy-v1.json"))), [1.0], -80,
             "Выгрузка занятости уже содержит порог, повторно его задавать не нужно"),
        ]
        for raw, source, durations, threshold, message in cases:
            with self.subTest(source=source is not None, durations=durations, threshold=threshold):
                with self.assertRaises(ValueError) as caught:
                    load_events(raw, source, durations, threshold)
                self.assertEqual(str(caught.exception), message)

    def test_a_pilot_result_artifact_is_a_recording_of_events(self):
        pilot = pilot_artifact(self.recording, self.protocol, None, THRESHOLD)
        self.assertEqual(load_events(pilot), json.loads(export_json(self.recording, self.protocol, None, THRESHOLD))["data"])
        self.assertEqual(export_json(pilot), export_json(self.recording, self.protocol, None, THRESHOLD))

    def test_events_per_bin_match_the_occupancy_summary(self):
        # The fixture: the grid is 100–102 Hz, the threshold is -97 dBm, the levels are whole numbers.
        data = json.loads(self.occupancy)["data"]
        threshold = data["occupancy"]["threshold_dbm"]
        listed = load_events(self.occupancy, protocol(fixture_carrier(data)), [1.0])
        self.assertEqual(listed["threshold_dbm"], float(threshold))
        per_bin = [0] * len(data["frequencies_hz"])
        for event in listed["events"]:
            per_bin[event["bin_index"]] += 1
            self.assertIs(type(event["level_dbm"]), float)
        self.assertEqual(per_bin, data["occupancy"]["exceedance_counts"])
        self.assertEqual(listed["summary"]["events"], sum(data["occupancy"]["exceedance_counts"]))
        explained = sum(1 for item in data["items"] if item["levels"][0] > threshold)
        self.assertEqual((listed["summary"]["explained"], listed["summary"]["unexplained"]),
                         (explained, listed["summary"]["events"] - explained))
        # Without durations the events are the same; the durations only shape the window.
        self.assertEqual(load_events(self.occupancy, protocol(fixture_carrier(data)))["events"], listed["events"])
        artifact = export_json(self.occupancy, protocol(fixture_carrier(data)), [1.0])
        self.assertEqual(export_json(artifact), artifact)
        self.assertEqual(load_events(artifact)["events"], listed["events"])

    def test_an_occupancy_export_without_a_protocol(self):
        data = json.loads(self.occupancy)["data"]
        listed = load_events(self.occupancy, None, [1.0])
        self.assertEqual(listed["summary"]["events"], sum(data["occupancy"]["exceedance_counts"]))
        self.assertEqual(listed["summary"]["explained"], None)

    def test_other_envelopes_are_refused_in_one_russian_line(self):
        damaged = (b"", b"[]", b"\xff", encode({"format": "openradioinspector-sweep-comparison", "format_version": 1,
                                                "data": {}}),
                   encode({"format": FORMAT, "format_version": 1, "data": {"window": 1}}),
                   encode({"format": FORMAT, "format_version": 2, "data": {}}))
        for raw in damaged:
            with self.subTest(head=raw[:50]):
                for reader in (lambda: load_events(raw), lambda: export_csv(raw), lambda: export_json(raw)):
                    with self.assertRaises(ValueError) as caught:
                        reader()
                    message = str(caught.exception)
                    self.assertRegex(message, "[А-Яа-яЁё]")
                    self.assertLessEqual(len(message), MAX_MESSAGE_CHARS)
                    self.assertNotRegex(message, r"[\x00-\x1f\x7f-\x9f]")
        # A recording of another format with a protocol is refused the way the pilot refuses it.
        other = encode({"format": "openradioinspector-sweep-comparison", "format_version": 1, "data": {}})
        with self.assertRaisesRegex(ValueError, "Нужна запись: выгрузка занятости, артефакт границ перехвата"):
            load_events(other, self.protocol, None, THRESHOLD)
        with self.assertRaises(ValueError) as caught:
            load_events(b" " * (2_100_000 + 1), None, None, THRESHOLD)
        self.assertEqual(str(caught.exception), "Файл превышает 2 100 000 байт")

    def test_a_protocol_that_is_not_one(self):
        with self.assertRaisesRegex(ValueError, "Нужен артефакт протокола контрольных передач"):
            load_events(self.recording, self.recording, None, THRESHOLD)
        with self.assertRaisesRegex(ValueError, "ended_at объекта протокола должен быть позже started_at"):
            load_events(self.recording, protocol(transmission("X", "c", (1, 0), (0, 500), 100_000_000)), None, THRESHOLD)

    def test_json_and_csv_that_could_not_be_read_back_are_refused(self):
        with patch.object(event_export, "MAX_ARTIFACT_BYTES", 200), self.assertRaises(ValueError) as caught:
            export_json(self.recording, self.protocol, None, THRESHOLD)
        self.assertEqual(str(caught.exception), "JSON превышает 2 100 000 байт; экспортируйте CSV или меньшее окно")
        with patch.object(event_export, "MAX_CSV_BYTES", 100), self.assertRaises(ValueError) as caught:
            export_csv(self.recording, self.protocol, None, THRESHOLD)
        self.assertEqual(str(caught.exception), "CSV превышает 16 MiB; экспортируйте меньшее окно")

    def test_a_dense_window_fits_the_csv_and_not_the_json(self):
        # 33 sweeps of 1024 bins, all above the threshold: too many events for the artifact, not for the CSV.
        grid = [100_000_000 + number for number in range(1024)]
        sweeps = [Sweep.from_dict({
            "id": f"sweep-{number}", "session_id": "session", "stream_id": "s",
            "interval": {"started_at": at(number, 0), "ended_at": at(number, 500)},
            "frequencies_hz": grid, "levels": [-60.0] * 1024, "level_unit": "dBm", "settings": {"rbw_hz": 10_000},
        }) for number in range(33)]
        context = calculate_sweep_context("session", sweeps[16], sweeps[:16], sweeps[17:], before=16, after=16)
        dense = dict(context, durations_seconds=[0.5], intercept=summarize_intercept(context, [0.5]))
        raw = encode({"format": INTERCEPT_FORMAT, "format_version": 1, "data": dense})
        with self.assertRaises(ValueError) as caught:
            export_json(raw, None, None, THRESHOLD)
        self.assertEqual(str(caught.exception), "JSON превышает 2 100 000 байт; экспортируйте CSV или меньшее окно")
        rows = self.rows(export_csv(raw, None, None, THRESHOLD))
        self.assertEqual((len(rows), rows[1][12:]), (33 * 1024 + 1, ["0", "100000000", "-60.0", "unknown", "unknown"]))
        # The largest window a context holds, 32 sweeps of 4096 bins, all above the threshold: neither output takes it.
        grid = [100_000_000 + number for number in range(4096)]
        sweeps = [Sweep.from_dict({
            "id": f"sweep-{number}", "session_id": "session", "stream_id": "s",
            "interval": {"started_at": at(number, 0), "ended_at": at(number, 500)},
            "frequencies_hz": grid, "levels": [-60.0] * 4096, "level_unit": "dBm", "settings": {"rbw_hz": 10_000},
        }) for number in range(32)]
        context = calculate_sweep_context("session", sweeps[16], sweeps[:16], sweeps[17:], before=16, after=15)
        largest = encode({"format": INTERCEPT_FORMAT, "format_version": 1,
                          "data": dict(context, durations_seconds=[0.5], intercept=summarize_intercept(context, [0.5]))})
        self.assertEqual(len(list_events(load_window(largest), None, THRESHOLD)["events"]), 131_072)
        with self.assertRaises(ValueError) as caught:
            export_csv(largest, None, None, THRESHOLD)
        self.assertEqual(str(caught.exception), "CSV превышает 16 MiB; экспортируйте меньшее окно")


class EventCommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.recording, _ = recording()
        self.protocol = protocol(*PILOT_ROWS)
        (self.root / "recording.json").write_bytes(self.recording)
        (self.root / "protocol.json").write_bytes(self.protocol)
        self.errors = io.StringIO()

    def run_command(self, *arguments, source="recording.json"):
        with patch("sys.stderr", self.errors):
            code = main([str(self.root / source), *arguments])
        message = self.errors.getvalue()
        self.errors.seek(0)
        self.errors.truncate(0)
        return code, message

    def test_csv_is_written_by_default_and_json_with_the_option(self):
        target = self.root / "events.csv"
        code, error = self.run_command("--protocol", str(self.root / "protocol.json"), "--output", str(target),
                                       "--threshold", "-80")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), export_csv(self.recording, self.protocol, None, -80.0).encode("utf-8"))
        artifact = self.root / "events.json"
        code, error = self.run_command("--protocol", str(self.root / "protocol.json"), "--output", str(artifact),
                                       "--threshold", "-80", "--json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(artifact.read_bytes(), export_json(self.recording, self.protocol, None, -80.0))
        again = self.root / "again.json"
        code, error = self.run_command("--output", str(again), "--json", source="events.json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(again.read_bytes(), artifact.read_bytes())
        check = self.root / "check.csv"
        code, error = self.run_command("--output", str(check), source="events.json")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(check.read_bytes(), export_csv(artifact.read_bytes()).encode("utf-8"))

    def test_a_recording_without_a_protocol_needs_a_threshold_and_an_occupancy_export_durations(self):
        target = self.root / "events.csv"
        code, error = self.run_command("--output", str(target))
        self.assertEqual((code, error), (2, "Ошибка экспорта: Для событий по порогу нужен порог dBm\n"))
        code, error = self.run_command("--output", str(target), "--threshold=-80")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(target.read_bytes(), export_csv(self.recording, None, None, -80.0).encode("utf-8"))
        data = fixture_envelope("sweep-occupancy-v1.json")
        (self.root / "occupancy.json").write_bytes(encode({"format": OCCUPANCY_FORMAT, "format_version": 1, "data": data}))
        (self.root / "carrier.json").write_bytes(protocol(fixture_carrier(data)))
        target = self.root / "occupancy.csv"
        code, error = self.run_command("--output", str(target), source="occupancy.json")
        self.assertEqual((code, error), (2, "Ошибка экспорта: Для экспорта занятости укажите длительности передачи\n"))
        code, error = self.run_command("--output", str(target), "--durations", "1", source="occupancy.json")
        self.assertEqual((code, error), (0, ""))
        self.assertIn("unknown", target.read_text(encoding="utf-8"))
        target = self.root / "explained.csv"
        code, error = self.run_command("--output", str(target), "--protocol", str(self.root / "carrier.json"),
                                       source="occupancy.json")
        self.assertEqual((code, error), (0, ""))
        self.assertNotIn("unknown", target.read_text(encoding="utf-8"))

    def test_an_existing_output_is_never_replaced_and_a_failed_write_leaves_nothing(self):
        target = self.root / "events.csv"
        target.write_text("хранится", encoding="utf-8")
        arguments = ("--protocol", str(self.root / "protocol.json"), "--output", str(target), "--threshold", "-80")
        code, error = self.run_command(*arguments)
        self.assertEqual(code, 2)
        self.assertEqual(error, f"Ошибка экспорта: Не записываю: {target} уже существует; существующие файлы "
                                "не заменяются\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "хранится")
        target.unlink()
        for name in ("os.link", "os.fsync"):
            with self.subTest(name=name), patch(f"radioinspector.event_export.{name}", side_effect=OSError(name)):
                code, error = self.run_command(*arguments)
                self.assertEqual(code, 2)
                self.assertTrue(error.startswith("Ошибка экспорта: "), error)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["protocol.json", "recording.json"])

    def test_a_threshold_that_is_not_a_number(self):
        target = self.root / "events.csv"
        for value in ("abc", "nan", "1e400"):
            with self.subTest(threshold=value):
                code, error = self.run_command("--output", str(target), f"--threshold={value}")
                self.assertEqual(code, 2)
                self.assertEqual(error, "Ошибка экспорта: Порог должен быть конечным числом dBm\n"
                                 if value == "1e400" else "Ошибка экспорта: Порог задаётся одним числом в dBm\n")
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
