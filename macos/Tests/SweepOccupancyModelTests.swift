import Foundation
import Testing
import SpektrKomandy
@testable import DvoynoyObzorSession

@Suite @MainActor
struct SweepOccupancyModelTests {
    private func fixture() throws -> (PlatformSweepOccupancy, PlatformSweep) {
        var url = URL(fileURLWithPath: #filePath)
        for _ in 0..<3 { url.deleteLastPathComponent() }
        let bytes = try Data(contentsOf: url.appendingPathComponent("tests/fixtures/sweep-occupancy-v1.json"))
        let analysis = try PlatformSweepOccupancy.validatedResponse(bytes)
        let envelope = try #require(JSONSerialization.jsonObject(with: bytes) as? [String: Any])
        let data = try #require(envelope["data"] as? [String: Any])
        var source = try #require((data["items"] as? [[String: Any]])?[2])
        source["session_id"] = data["session_id"]; source["stream_id"] = data["stream_id"]
        source["frequencies_hz"] = data["frequencies_hz"]
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        return (analysis, try decoder.decode(PlatformSweep.self, from: JSONSerialization.data(withJSONObject: source)))
    }
    private func configure(_ model: SweepContextModel, source: PlatformSweep) throws -> PlatformClient {
        let client = try PlatformClient(baseURL: "https://example.test")
        model.thresholdText = "-97"
        model.configure(client: client, scope: .init(server: "local", session: "session", stream: "s"), sweeps: [source])
        return client
    }
    private func wait(_ predicate: () -> Bool) async throws {
        for _ in 0..<200 {
            if predicate() { return }
            try await Task.sleep(nanoseconds: 5_000_000)
        }
        Issue.record("Timed out waiting for occupancy state")
    }

    @Test func occupancySelectionPollingAndExactExport() async throws {
        let (analysis, source) = try fixture()
        var calls = 0
        let model = SweepContextModel(fetchOccupancy: { _, session, sweep, before, after, threshold in
            calls += 1
            #expect(session == "session" && sweep == "sweep-3" && before == 2 && after == 2 && threshold == -97)
            return analysis
        })
        let client = try configure(model, source: source)
        model.load(withOccupancy: true); model.load(withOccupancy: true)
        try await wait { !model.pending }
        #expect(calls == 1 && model.occupancyResult == analysis)
        model.configure(client: client, scope: .init(server: "local", session: "session", stream: "s"), sweeps: [])
        #expect(model.occupancyResult == analysis && model.anchor?.id == "sweep-3")
        let ticket = try #require(model.beginExport())
        #expect(model.beginExport() == nil)
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".json")
        defer { try? FileManager.default.removeItem(at: url) }
        model.finishExport(ticket, to: url)
        #expect(try Data(contentsOf: url) == analysis.exportData())
        #expect(!model.exporting)
    }

    @Test func staleExportAndCancelledDialogDoNotWrite() async throws {
        let (analysis, source) = try fixture()
        for action in ["threshold", "reset", "cancel"] {
            let model = SweepContextModel(fetchOccupancy: { _, _, _, _, _, _ in analysis })
            _ = try configure(model, source: source)
            model.load(withOccupancy: true); try await wait { !model.pending }
            let ticket = try #require(model.beginExport())
            let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".json")
            defer { try? FileManager.default.removeItem(at: url) }
            if action == "threshold" { model.thresholdText = "-90" }
            if action == "reset" { model.reset() }
            model.finishExport(ticket, to: action == "cancel" ? nil : url)
            #expect(!FileManager.default.fileExists(atPath: url.path))
            #expect(!model.exporting)
        }
    }

    @Test func thresholdEditDiscardsLateResponse() async throws {
        let (analysis, source) = try fixture()
        var continuation: CheckedContinuation<PlatformSweepOccupancy, Error>?
        let model = SweepContextModel(fetchOccupancy: { _, _, _, _, _, _ in
            try await withCheckedThrowingContinuation { continuation = $0 }
        })
        _ = try configure(model, source: source)
        model.load(withOccupancy: true); try await wait { continuation != nil }
        model.thresholdText = "-90"
        continuation?.resume(returning: analysis)
        for _ in 0..<10 { await Task.yield() }
        #expect(model.result == nil && model.occupancyResult == nil && !model.pending)
        #expect(model.beginExport() == nil)
    }

    @Test func invalidAndMismatchedThresholdNeverBecomeResults() async throws {
        let (analysis, source) = try fixture()
        var calls = 0
        let model = SweepContextModel(fetchOccupancy: { _, _, _, _, _, _ in calls += 1; return analysis })
        _ = try configure(model, source: source)
        for text in ["", "NaN", "inf", "1e999"] {
            model.thresholdText = text; model.load(withOccupancy: true)
            #expect(!model.pending && model.errorText != nil)
        }
        #expect(calls == 0)
        model.thresholdText = "-96"; model.load(withOccupancy: true)
        try await wait { !model.pending }
        #expect(calls == 1 && model.errorText != nil && model.occupancyResult == nil)
    }

    private func interceptFixture() throws -> (PlatformSweepIntercept, PlatformSweep) {
        var url = URL(fileURLWithPath: #filePath)
        for _ in 0..<3 { url.deleteLastPathComponent() }
        let baseBytes = try Data(contentsOf: url.appendingPathComponent("tests/fixtures/sweep-occupancy-v1.json"))
        let baseText = String(decoding: baseBytes, as: UTF8.self)
        let splice = """
        "durations_seconds": [0.5, 2.0],
        "intercept": {
          "method": "periodic_scan_bounds",
          "durations_seconds": [0.5, 2.0],
          "cycle_count": 4,
          "cycle_time_seconds": 8.0,
          "covered_time_seconds": 4.0,
          "covered_fraction": 0.5,
          "revisit_seconds": {"min": 2.0, "median": 2.0, "max": 2.0},
          "covered_cycle_seconds": {"min": 1.0, "median": 1.0, "max": 1.0},
          "blind_seconds": {"min": 1.0, "median": 1.0, "max": 1.0},
          "guaranteed_seconds": {"lower": 1.0, "sequential": 1.0, "upper": 1.0},
          "intercept": [
            {"seconds": 0.5, "lower": 0.75, "sequential": 0.75, "upper": 0.75},
            {"seconds": 2.0, "lower": 1.0, "sequential": 1.0, "upper": 1.0}
          ],
          "detection_probability": null
        },
        "occupancy":
        """
        let bytes = Data(baseText.replacingOccurrences(of: "\"occupancy\":", with: splice).utf8)
        let analysis = try PlatformSweepIntercept.validatedResponse(bytes)
        let (_, source) = try fixture()
        return (analysis, source)
    }

    @Test func interceptLoadDurationsEditAndExactExport() async throws {
        let (analysis, source) = try interceptFixture()
        var calls = 0
        let model = SweepContextModel(fetchIntercept: { _, session, sweep, before, after, durations in
            calls += 1
            #expect(session == "session" && sweep == "sweep-3" && before == 2 && after == 2 && durations == [0.5, 2.0])
            return analysis
        })
        let client = try configure(model, source: source)
        for bad in ["", "0", "-1", "86401", "1, 1", "abc"] {
            model.durationsText = bad; model.loadIntercept()
            #expect(!model.pending && model.errorText != nil)
        }
        #expect(calls == 0)
        model.durationsText = "2, 0.5"
        model.loadIntercept(); model.loadIntercept()
        try await wait { !model.pending }
        #expect(calls == 1 && model.interceptResult == analysis)
        model.configure(client: client, scope: .init(server: "local", session: "session", stream: "s"), sweeps: [])
        #expect(model.interceptResult == analysis)
        let ticket = try #require(model.beginExport())
        #expect(ticket.filename == "sweep-intercept.json")
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".json")
        defer { try? FileManager.default.removeItem(at: url) }
        model.finishExport(ticket, to: url)
        #expect(try Data(contentsOf: url) == analysis.exportData())
        model.durationsText = "1.0"
        #expect(model.interceptResult == nil && model.beginExport() == nil)
    }

    private func conclusionFixture(threshold: Double? = -97.0) throws -> (PlatformObservationConclusion, PlatformSweep) {
        let (interceptAnalysis, source) = try interceptFixture()
        let exportedIntercept = try interceptAnalysis.exportData()
        let exportedObj = try #require(JSONSerialization.jsonObject(with: exportedIntercept) as? [String: Any])
        let windowObj = try #require(exportedObj["data"] as? [String: Any])
        let windowData = try JSONSerialization.data(withJSONObject: windowObj)
        let windowText = String(decoding: windowData, as: UTF8.self).replacingOccurrences(of: "9007199254740992", with: "9007199254740993")
        let thresholdJSON = threshold.map { "\($0)" } ?? "null"
        let registeredJSON: String
        if let threshold {
            registeredJSON = """
            {
              "threshold_dbm": \(threshold),
              "comparison": "strictly_greater",
              "exceeding_samples": 6,
              "sample_count": 5,
              "bins_with_exceedance": 3,
              "bins": 3,
              "exceedance_counts": [2, 2, 2],
              "top_bins": [{"offset": 0, "frequency_hz": 100, "exceeding": 2, "samples": 5}]
            }
            """
        } else {
            registeredJSON = "null"
        }
        let envelope = """
        {
          "contract": "openradioinspector-platform",
          "contract_version": 1,
          "data": {
            "window": \(windowText),
            "threshold_dbm": \(thresholdJSON),
            "conclusion": {
              "method": "window_observation_conclusion",
              "conditions": {
                "started_at": "2026-11-11T00:00:01.000000Z",
                "ended_at": "2026-11-11T00:00:10.000000Z",
                "duration_seconds": 9.0,
                "min_hz": 100,
                "max_hz": 102,
                "points": 3,
                "level_unit": "dBm",
                "sweeps": 5,
                "anchor_id": "sweep-3",
                "stream_id": "s",
                "session_id": "session",
                "requested": {"before": 2, "after": 2},
                "missing": {"before": 0, "after": 0},
                "complete": true
              },
              "peak": {"level": -95.0, "frequency_hz": 100, "offset": 0, "sweep_id": "sweep-2"},
              "registered": \(registeredJSON),
              "timing": {
                "cycle_count": 4,
                "bounds": [
                  {"seconds": 0.5, "at_least": 0.75, "sequential": 0.75, "at_most": 0.75},
                  {"seconds": 2.0, "at_least": 1.0, "sequential": 1.0, "at_most": 1.0}
                ],
                "shortest_covering_seconds": 1.0,
                "blind_median_seconds": 1.0,
                "blind_max_seconds": 1.0
              },
              "detection_probability": null,
              "not_established": [
                {"code": "absence", "text": "«Не обнаружено» не означает «отсутствует»."},
                {"code": "probability", "text": "Вероятность обнаружения не оценивалась."},
                {"code": "missed_transmitter", "text": "Активный передатчик мог остаться незамеченным."},
                {"code": "one_frequency", "text": "Оценки даны для одной частоты сетки."}
              ]
            }
          }
        }
        """
        let analysis = try PlatformObservationConclusion.validatedResponse(Data(envelope.utf8))
        return (analysis, source)
    }

    @Test func conclusionLoadWithAndWithoutThresholdAndExactExport() async throws {
        let (withThr, source) = try conclusionFixture(threshold: -97.0)
        let (withoutThr, _) = try conclusionFixture(threshold: nil)
        var observedThresholds: [Double?] = []
        let model = SweepContextModel(fetchConclusion: { _, session, sweep, before, after, durations, threshold in
            observedThresholds.append(threshold)
            #expect(session == "session" && sweep == "sweep-3" && before == 2 && after == 2 && durations == [0.5, 2.0])
            return threshold == nil ? withoutThr : withThr
        })
        _ = try configure(model, source: source)
        model.durationsText = "2, 0.5"
        model.thresholdText = "-97"
        model.loadConclusion()
        try await wait { !model.pending }
        #expect(observedThresholds == [Optional(-97.0)] && model.conclusionResult == withThr)
        let ticket = try #require(model.beginExport())
        #expect(ticket.filename == "observation-conclusion.json")
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".json")
        defer { try? FileManager.default.removeItem(at: url) }
        model.finishExport(ticket, to: url)
        #expect(try Data(contentsOf: url) == withThr.exportData())

        model.thresholdText = "   "
        model.loadConclusion()
        try await wait { !model.pending }
        #expect(observedThresholds.count == 2 && observedThresholds[1] == nil && model.conclusionResult == withoutThr)
    }

    private func journalFixture(maxGap: Double? = 2.5) throws -> PlatformSessionJournal {
        let gapJSON = maxGap.map { "\($0)" } ?? "null"
        let threshold = maxGap ?? 3.0
        let thresholdFrom = maxGap == nil ? "median_cycle" : "option"
        let recordSha = String(repeating: "a", count: 64)
        let journalSha = String(repeating: "b", count: 64)
        let envelope = """
        {
          "contract": "openradioinspector-platform",
          "contract_version": 1,
          "data": {
            "source": {
              "session_id": "session",
              "stream_id": "s",
              "from": null,
              "until": null,
              "boundary": 4,
              "sweeps_boundary": 3,
              "sweeps": 3,
              "events": 4,
              "record_sha256": "\(recordSha)",
              "journal_sha256": "\(journalSha)"
            },
            "max_gap_seconds": \(gapJSON),
            "journal": {
              "method": "archive_session_journal",
              "source": {
                "session_id": "session",
                "stream_id": "s",
                "from": null,
                "until": null,
                "boundary": 4,
                "sweeps_boundary": 3,
                "sweeps": 3,
                "events": 4,
                "record_sha256": "\(recordSha)",
                "journal_sha256": "\(journalSha)"
              },
              "conditions": {
                "session_id": "session",
                "stream_id": "s",
                "session_name": "Смена 1",
                "from": null,
                "until": null,
                "started_at": "2026-12-07T08:00:00Z",
                "ended_at": "2026-12-07T08:00:12.500000Z",
                "duration_seconds": 12.5,
                "before_seconds": null,
                "after_seconds": null,
                "sweeps": 3,
                "boundary": 4,
                "sweeps_boundary": 3,
                "median_cycle_seconds": 1.0,
                "break_threshold_seconds": \(threshold),
                "threshold_from": "\(thresholdFrom)",
                "events": 4,
                "listed_events": 1,
                "large_meta": 9007199254740993
              },
              "events": [
                {"sequence": 1, "event_type": "session.started", "occurred_at": "2026-12-07T08:00:00Z"}
              ],
              "counts": {"session.started": 1, "sweep.received": 3},
              "breaks": {
                "count": 1,
                "total_seconds": 10.0,
                "share": 0.8,
                "largest": []
              },
              "not_established": [
                {"code": "selection", "text": "Журнал относится к событиям и свипам, записанным в архив к моменту чтения."},
                {"code": "ether", "text": "Журнал описывает запись, а не эфир."}
              ]
            }
          }
        }
        """
        return try PlatformSessionJournal.validatedResponse(Data(envelope.utf8))
    }

    @Test func journalLoadWithDefaultAndExplicitGapAndExactExport() async throws {
        let (_, source) = try conclusionFixture(threshold: -97.0)
        let withGap = try journalFixture(maxGap: 2.5)
        let withoutGap = try journalFixture(maxGap: nil)
        var observedGaps: [Double?] = []
        let model = SweepContextModel(fetchJournal: { _, session, stream, from, until, gap in
            observedGaps.append(gap)
            #expect(session == "session" && stream == "s" && from == nil && until == nil)
            return gap == nil ? withoutGap : withGap
        })
        _ = try configure(model, source: source)
        model.journalGapText = "-1"
        model.loadJournal()
        #expect(observedGaps.isEmpty && model.errorText != nil)

        model.journalGapText = "2.5"
        model.loadJournal()
        try await wait { !model.pending }
        #expect(observedGaps == [Optional(2.5)] && model.journalResult == withGap)
        let ticket = try #require(model.beginExport())
        #expect(ticket.filename == "session-journal.json")
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".json")
        defer { try? FileManager.default.removeItem(at: url) }
        model.finishExport(ticket, to: url)
        #expect(try Data(contentsOf: url) == withGap.exportData())

        model.journalGapText = "   "
        #expect(model.journalResult == nil && model.beginExport() == nil)
        model.loadJournal()
        try await wait { !model.pending }
        #expect(observedGaps.count == 2 && observedGaps[1] == nil && model.journalResult == withoutGap)
    }

    private func periodFixture(threshold: Double = -91.0) throws -> PlatformPeriodConclusion {
        let recordSha = String(repeating: "c", count: 64)
        let envelope = """
        {
          "contract": "openradioinspector-platform",
          "contract_version": 1,
          "data": {
            "source": {
              "session_id": "session",
              "stream_id": "s",
              "from": null,
              "until": "2026-12-07T09:00:00Z",
              "boundary": 4,
              "sweeps": 3,
              "record_sha256": "\(recordSha)"
            },
            "threshold_dbm": \(threshold),
            "durations_seconds": [0.5, 2.0],
            "conclusion": {
              "method": "archive_period_observation_conclusion",
              "source": {
                "session_id": "session",
                "stream_id": "s",
                "from": null,
                "until": "2026-12-07T09:00:00Z",
                "boundary": 4,
                "sweeps": 3,
                "record_sha256": "\(recordSha)"
              },
              "conditions": {
                "session_id": "session",
                "stream_id": "s",
                "session_name": "Смена 1",
                "from": null,
                "until": "2026-12-07T09:00:00Z",
                "started_at": "2026-12-07T08:00:00Z",
                "ended_at": "2026-12-07T08:00:12.500000Z",
                "duration_seconds": 12.5,
                "before_seconds": null,
                "after_seconds": 3587.5,
                "sweeps": 3,
                "runs": 1,
                "boundary": 4,
                "large_meta": 9007199254740993
              },
              "runs": [
                {
                  "started_at": "2026-12-07T08:00:00Z",
                  "ended_at": "2026-12-07T08:00:12.500000Z",
                  "duration_seconds": 12.5,
                  "first_sweep_id": "sweep-1",
                  "last_sweep_id": "sweep-3",
                  "min_hz": 100000000,
                  "max_hz": 100200000,
                  "points": 3,
                  "sweeps": 3,
                  "settings_variants": 1,
                  "registered": {
                    "threshold_dbm": \(threshold),
                    "comparison": "strictly_greater",
                    "exceeding_samples": 3,
                    "sample_count": 3,
                    "bins_with_exceedance": 1,
                    "bins": 3,
                    "exceedance_counts": [0, 3, 0],
                    "top_bins": [
                      {"offset": 1, "frequency_hz": 100100000, "exceeding": 3, "samples": 3}
                    ]
                  },
                  "peak": {
                    "level": -90.0,
                    "frequency_hz": 100100000,
                    "offset": 1,
                    "sweep_id": "sweep-1"
                  },
                  "timing": {
                    "cycle_count": 2,
                    "bounds": [
                      {"seconds": 0.5, "at_least": 0.5, "sequential": 0.5, "at_most": 0.5},
                      {"seconds": 2.0, "at_least": 0.5, "sequential": 0.5, "at_most": 0.5}
                    ],
                    "shortest_covering_seconds": 10.5,
                    "blind_median_seconds": 5.25,
                    "blind_max_seconds": 10.0
                  },
                  "period_share": 1.0
                }
              ],
              "registered": {
                "threshold_dbm": \(threshold),
                "comparison": "strictly_greater",
                "exceeding_samples": 3,
                "samples": 9,
                "runs_with_exceedance": 1
              },
              "peak": {
                "level": -90.0,
                "frequency_hz": 100100000,
                "offset": 1,
                "sweep_id": "sweep-1",
                "run": 1
              },
              "between_sweeps": {
                "count": 2,
                "total_seconds": 10.5,
                "largest": []
              },
              "durations_seconds": [0.5, 2.0],
              "detection_probability": null,
              "not_established": [
                {"code": "selection", "text": "Заключение относится к свипам, записанным в архив к моменту чтения."},
                {"code": "absence", "text": "«Не обнаружено» не означает «отсутствует»."},
                {"code": "probability", "text": "Вероятность обнаружения не оценивалась."},
                {"code": "missed_transmitter", "text": "Активный передатчик мог остаться незамеченным."},
                {"code": "one_frequency", "text": "Оценки даны для одной частоты сетки."}
              ]
            }
          }
        }
        """
        return try PlatformPeriodConclusion.validatedResponse(Data(envelope.utf8))
    }

    @Test func periodLoadAndExactExport() async throws {
        let (_, source) = try conclusionFixture(threshold: -97.0)
        let fixture = try periodFixture(threshold: -91.0)
        var calls = 0
        let model = SweepContextModel(fetchPeriod: { _, session, threshold, durations, stream, from, until in
            calls += 1
            #expect(session == "session" && threshold == -91.0 && durations == [0.5, 2.0])
            #expect(stream == "s" && from == nil && until == "2026-12-07T09:00:00Z")
            return fixture
        })
        _ = try configure(model, source: source)
        model.thresholdText = "   "
        model.loadPeriod()
        #expect(calls == 0 && model.errorText != nil)

        model.thresholdText = "-91"
        model.durationsText = "2.0, 0.5"
        model.journalUntilText = "2026-12-07T09:00:00Z"
        model.loadPeriod()
        try await wait { !model.pending }
        #expect(calls == 1 && model.periodResult == fixture)
        let ticket = try #require(model.beginExport())
        #expect(ticket.filename == "period-conclusion.json")
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".json")
        defer { try? FileManager.default.removeItem(at: url) }
        model.finishExport(ticket, to: url)
        #expect(try Data(contentsOf: url) == fixture.exportData())
    }

    private func dossierFixture(frequency: Int64 = 100_100_000, threshold: Double = -91.0, maxGap: Double? = nil) throws -> PlatformCandidateDossier {
        let recordSha = String(repeating: "d", count: 64)
        let gapJSON = maxGap.map { "\($0)" } ?? "null"
        let thresholdFrom = maxGap == nil ? "median_cycle" : "option"
        let breakThreshold = maxGap ?? 3.0
        let envelope = """
        {
          "contract": "openradioinspector-platform",
          "contract_version": 1,
          "data": {
            "source": {
              "session_id": "session",
              "stream_id": "s",
              "from": null,
              "until": "2026-12-07T09:00:00Z",
              "boundary": 4,
              "sweeps": 3,
              "frequency_hz": \(frequency),
              "record_sha256": "\(recordSha)"
            },
            "frequency_hz": \(frequency),
            "threshold_dbm": \(threshold),
            "max_gap_seconds": \(gapJSON),
            "dossier": {
              "method": "archive_candidate_dossier",
              "source": {
                "session_id": "session",
                "stream_id": "s",
                "from": null,
                "until": "2026-12-07T09:00:00Z",
                "boundary": 4,
                "sweeps": 3,
                "frequency_hz": \(frequency),
                "record_sha256": "\(recordSha)"
              },
              "conditions": {
                "session_id": "session",
                "stream_id": "s",
                "from": null,
                "until": "2026-12-07T09:00:00Z",
                "started_at": "2026-12-07T08:00:00Z",
                "ended_at": "2026-12-07T08:00:12.500000Z",
                "duration_seconds": 12.5,
                "before_seconds": null,
                "after_seconds": 3587.5,
                "sweeps": 3,
                "boundary": 4,
                "frequency_hz": \(frequency),
                "threshold_dbm": \(threshold),
                "comparison": "strictly_greater",
                "median_cycle_seconds": 1.0,
                "break_threshold_seconds": \(breakThreshold),
                "threshold_from": "\(thresholdFrom)",
                "covering_sweeps": 3,
                "settings_variants": 1,
                "breaks": 0,
                "large_meta": 9007199254740993
              },
              "levels": {
                "exceeding_sweeps": 2,
                "min": -88.0,
                "median": -85.0,
                "max": -82.0,
                "max_sweep_id": "sweep-2"
              },
              "episodes": {
                "count": 1,
                "total_seconds": 1.5,
                "single_sweep": 0,
                "kept": 1,
                "share": 0.12,
                "list": [
                  {
                    "from": "2026-12-07T08:00:00Z",
                    "until": "2026-12-07T08:00:01.500000Z",
                    "seconds": 1.5,
                    "sweeps": 2,
                    "first_sweep_id": "sweep-1",
                    "last_sweep_id": "sweep-2",
                    "min_level": -88.0,
                    "max_level": -82.0,
                    "peak_sweep_id": "sweep-2",
                    "width": {
                      "bins": 2,
                      "min_hz": \(frequency),
                      "max_hz": \(frequency + 100_000),
                      "sweep_id": "sweep-2",
                      "reaches_edge": false
                    }
                  }
                ]
              },
              "schedule": null,
              "not_established": [
                {"code": "selection", "text": "Карточка относится к свипам, записанным в архив к моменту чтения."},
                {"code": "identification", "text": "Превышение порога на частоте не опознаёт источник."},
                {"code": "absence", "text": "Отсутствие превышений не означает отсутствия передатчика."},
                {"code": "probability", "text": "Короткие передачи между свипами могли остаться незамеченными."},
                {"code": "width", "text": "Ширина посчитана по отсчётам сетки строго выше того же порога."}
              ]
            }
          }
        }
        """
        return try PlatformCandidateDossier.validatedResponse(Data(envelope.utf8))
    }

    @Test func dossierLoadAndExactExport() async throws {
        let (_, source) = try conclusionFixture(threshold: -97.0)
        let fixture = try dossierFixture(frequency: 100_100_000, threshold: -91.0, maxGap: 2.5)
        var calls = 0
        let model = SweepContextModel(fetchDossier: { _, session, frequency, threshold, stream, from, until, gap in
            calls += 1
            #expect(session == "session" && frequency == 100_100_000 && threshold == -91.0)
            #expect(stream == "s" && from == nil && until == "2026-12-07T09:00:00Z" && gap == 2.5)
            return fixture
        })
        _ = try configure(model, source: source)
        model.dossierFrequencyText = "100.5"
        model.thresholdText = "-91"
        model.loadDossier()
        #expect(calls == 0 && model.errorText != nil)

        model.dossierFrequencyText = "100100000"
        model.journalUntilText = "2026-12-07T09:00:00Z"
        model.journalGapText = "2.5"
        model.loadDossier()
        try await wait { !model.pending }
        #expect(calls == 1 && model.dossierResult == fixture)
        let ticket = try #require(model.beginExport())
        #expect(ticket.filename == "candidate-dossier.json")
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".json")
        defer { try? FileManager.default.removeItem(at: url) }
        model.finishExport(ticket, to: url)
        #expect(try Data(contentsOf: url) == fixture.exportData())
    }

    private func baselineFixture(increase: Double = 6.0) throws -> PlatformArchiveBaseline {
        let recordSha = String(repeating: "e", count: 64)
        let baselineSha = String(repeating: "f", count: 64)
        let envelope = """
        {
          "contract": "openradioinspector-platform",
          "contract_version": 1,
          "data": {
            "source": {
              "session_id": "session",
              "stream_id": "s",
              "from": "2026-12-07T08:00:12Z",
              "until": null,
              "baseline_from": null,
              "baseline_until": "2026-12-07T08:00:12Z",
              "boundary": 6,
              "sweeps": 3,
              "baseline_sweeps": 3,
              "record_sha256": "\(recordSha)",
              "baseline_sha256": "\(baselineSha)"
            },
            "increase_db": \(increase),
            "difference": {
              "method": "archive_baseline_difference",
              "source": {
                "session_id": "session",
                "stream_id": "s",
                "from": "2026-12-07T08:00:12Z",
                "until": null,
                "baseline_from": null,
                "baseline_until": "2026-12-07T08:00:12Z",
                "boundary": 6,
                "sweeps": 3,
                "baseline_sweeps": 3,
                "record_sha256": "\(recordSha)",
                "baseline_sha256": "\(baselineSha)"
              },
              "conditions": {
                "session_id": "session",
                "stream_id": "s",
                "from": "2026-12-07T08:00:12Z",
                "until": null,
                "started_at": "2026-12-07T08:00:12Z",
                "ended_at": "2026-12-07T08:00:14.500000Z",
                "duration_seconds": 2.5,
                "before_seconds": 0.0,
                "after_seconds": null,
                "sweeps": 3,
                "boundary": 6,
                "increase_db": \(increase),
                "comparison": "at_least",
                "baseline": {
                  "from": null,
                  "until": "2026-12-07T08:00:12Z",
                  "started_at": "2026-12-07T08:00:00Z",
                  "ended_at": "2026-12-07T08:00:02.500000Z",
                  "duration_seconds": 2.5,
                  "before_seconds": null,
                  "after_seconds": 9.5,
                  "sweeps": 3
                },
                "between_seconds": 9.5,
                "large_meta": 9007199254740993
              },
              "runs": [
                {
                  "started_at": "2026-12-07T08:00:12Z",
                  "ended_at": "2026-12-07T08:00:14.500000Z",
                  "duration_seconds": 2.5,
                  "first_sweep_id": "sweep-3",
                  "last_sweep_id": "sweep-5",
                  "min_hz": 100000000,
                  "max_hz": 100200000,
                  "points": 3,
                  "sweeps": 3,
                  "compared": true,
                  "baseline_sweeps": 3,
                  "settings_variants": 1,
                  "registered": {
                    "increase_db": \(increase),
                    "comparison": "at_least",
                    "exceeding_samples": 2,
                    "samples": 9,
                    "bins_with_exceedance": 1
                  },
                  "baseline_levels": [-90.0, -91.0, -92.0],
                  "bins": []
                }
              ],
              "registered": {
                "increase_db": \(increase),
                "comparison": "at_least",
                "exceeding_samples": 0,
                "samples": 9,
                "runs_compared": 1,
                "runs_without_baseline": 0
              },
              "peak": null,
              "not_established": [
                {"code": "selection", "text": "Заключение относится к свипам, записанным в архив к моменту чтения."},
                {"code": "absence", "text": "«Не обнаружено» не означает «отсутствует»."},
                {"code": "probability", "text": "Вероятность обнаружения не оценивалась."},
                {"code": "missed_transmitter", "text": "Активный передатчик мог остаться незамеченным."},
                {"code": "polluted", "text": "Эталон — медиана по свипам эталонного периода."},
                {"code": "stale", "text": "Эталон мог устареть."}
              ]
            }
          }
        }
        """
        return try PlatformArchiveBaseline.validatedResponse(Data(envelope.utf8))
    }

    @Test func baselineLoadAndExactExport() async throws {
        let (_, source) = try conclusionFixture(threshold: -97.0)
        let fixture = try baselineFixture(increase: 6.0)
        var calls = 0
        let model = SweepContextModel(fetchBaseline: { _, session, increase, stream, bFrom, bUntil, from, until in
            calls += 1
            #expect(session == "session" && increase == 6.0 && stream == "s")
            #expect(bFrom == nil && bUntil == "2026-12-07T08:00:12Z" && from == nil && until == nil)
            return fixture
        })
        _ = try configure(model, source: source)
        model.loadBaseline()
        #expect(calls == 0 && model.errorText != nil)

        model.baselineUntilText = "2026-12-07T08:00:12Z"
        model.baselineIncreaseText = "6"
        model.loadBaseline()
        try await wait { !model.pending }
        #expect(calls == 1 && model.baselineResult == fixture)
        let ticket = try #require(model.beginExport())
        #expect(ticket.filename == "archive-baseline.json")
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString + ".json")
        defer { try? FileManager.default.removeItem(at: url) }
        model.finishExport(ticket, to: url)
        #expect(try Data(contentsOf: url) == fixture.exportData())
    }
}
