import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Foundation
import Testing
@testable import SpektrKomandy

@Suite(.serialized)
struct SweepOccupancyTests {
    private func fixture() throws -> Data {
        var url = URL(fileURLWithPath: #filePath)
        for _ in 0..<5 { url.deleteLastPathComponent() }
        return try Data(contentsOf: url.appendingPathComponent("tests/fixtures/sweep-occupancy-v1.json"))
    }

    @Test func coreFixtureAndLosslessExport() throws {
        let bytes = try fixture(), result = try PlatformSweepOccupancy.validatedResponse(bytes)
        #expect(result.occupancy.exceedanceCounts == [2, 2, 2])
        #expect(result.occupancy.sampleFractions == [0.4, 0.4, 0.4])
        #expect(result.occupancy.acquisitionGapCount == 4)
        #expect(result.context.items.count == 5)
        let output = try result.exportData()
        let text = String(decoding: output, as: UTF8.self)
        #expect(text.contains("9007199254740993"))
        #expect(text.contains("key_with_underscores"))
        #expect(output.range(of: try platformRawPayload(bytes)) != nil)
        let envelope = try #require(JSONSerialization.jsonObject(with: output) as? [String: Any])
        #expect(envelope["format"] as? String == "openradioinspector-sweep-occupancy")
        #expect(envelope["format_version"] as? Int == 1)
    }

    @Test func rejectsMalformedSummariesAndDuplicateKeys() throws {
        let raw = try fixture()
        let original = try #require(JSONSerialization.jsonObject(with: raw) as? [String: Any])
        let mutations: [(String, Any)] = [
            ("method", "rf_time"), ("comparison", "greater_or_equal"), ("sample_count", 4),
            ("exceedance_counts", [6, 2, 2]), ("sample_fractions", [0.4, 0, 0.4]),
            ("acquisition_span_seconds", -1), ("acquisition_covered_seconds", 9),
            ("acquisition_gap_seconds", 0), ("acquisition_gap_count", 5), ("rf_time_occupancy", 0),
        ]
        for (key, value) in mutations {
            var envelope = original
            var data = try #require(envelope["data"] as? [String: Any])
            var summary = try #require(data["occupancy"] as? [String: Any])
            summary[key] = value; data["occupancy"] = summary; envelope["data"] = data
            let bytes = try JSONSerialization.data(withJSONObject: envelope)
            #expect(throws: (any Error).self) { try PlatformSweepOccupancy.validatedResponse(bytes) }
        }
        let duplicate = String(decoding: raw, as: UTF8.self).replacingOccurrences(of: "\"sample_count\": 5", with: "\"sample_count\": 5, \"sample_count\": 5")
        #expect(throws: (any Error).self) { try PlatformSweepOccupancy.validatedResponse(Data(duplicate.utf8)) }
    }

    @Test func decodedOnlyResultCannotClaimLosslessExport() throws {
        let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
        let result = try decoder.decode(PlatformSweepOccupancy.self, from: platformRawPayload(fixture()))
        #expect(throws: (any Error).self) { try result.exportData() }
    }

    private final class Stub: URLProtocol {
        static var response = Data()
        static var lastRequest: URLRequest?
        override class func canInit(with request: URLRequest) -> Bool { true }
        override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
        override func startLoading() {
            Self.lastRequest = request
            guard let url = request.url, let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil) else { return }
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Self.response)
            client?.urlProtocolDidFinishLoading(self)
        }
        override func stopLoading() {}
    }

    @Test func clientCorrelatesThresholdAndWindowAndRetainsWireJSON() async throws {
        Stub.response = try fixture(); Stub.lastRequest = nil
        let configuration = URLSessionConfiguration.ephemeral; configuration.protocolClasses = [Stub.self]
        let client = try PlatformClient(baseURL: "https://example.test", session: URLSession(configuration: configuration))
        let result = try await client.sweepOccupancy(sessionID: "session", sweepID: "sweep-3", before: 2, after: 2, thresholdDbm: -97)
        #expect(Stub.lastRequest?.url?.path == "/api/v1/sessions/session/sweep-occupancy")
        #expect(Stub.lastRequest?.httpMethod == "POST")
        #expect(String(decoding: try result.exportData(), as: UTF8.self).contains("9007199254740993"))
        for threshold in [-96.0, .infinity, .nan] {
            await #expect(throws: (any Error).self) {
                try await client.sweepOccupancy(sessionID: "session", sweepID: "sweep-3", before: 2, after: 2, thresholdDbm: threshold)
            }
        }
        await #expect(throws: (any Error).self) {
            try await client.sweepOccupancy(sessionID: "session", sweepID: "other", before: 2, after: 2, thresholdDbm: -97)
        }
    }

    private func interceptFixture() throws -> Data {
        let baseText = String(decoding: try fixture(), as: UTF8.self)
        let interceptJSON = """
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
        let replaced = baseText.replacingOccurrences(of: "\"occupancy\":", with: interceptJSON)
        return Data(replaced.utf8)
    }

    @Test func interceptValidationLosslessExportAndClientEndpoint() async throws {
        let bytes = try interceptFixture()
        let result = try PlatformSweepIntercept.validatedResponse(bytes)
        #expect(result.durationsSeconds == [0.5, 2.0])
        #expect(result.intercept.cycleCount == 4)
        #expect(result.intercept.intercept.count == 2)
        let output = try result.exportData()
        let text = String(decoding: output, as: UTF8.self)
        #expect(text.contains("9007199254740993"))
        let envelope = try #require(JSONSerialization.jsonObject(with: output) as? [String: Any])
        #expect(envelope["format"] as? String == "openradioinspector-sweep-intercept")
        #expect(envelope["format_version"] as? Int == 1)

        // Fail-closed: non-null detection_probability and broken lower <= sequential <= upper are rejected
        let nonNullProb = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: "\"detection_probability\": null", with: "\"detection_probability\": 0.5")
        #expect(throws: (any Error).self) { try PlatformSweepIntercept.validatedResponse(Data(nonNullProb.utf8)) }
        let brokenOrder = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: "\"lower\": 0.75, \"sequential\": 0.75", with: "\"lower\": 0.9, \"sequential\": 0.75")
        #expect(throws: (any Error).self) { try PlatformSweepIntercept.validatedResponse(Data(brokenOrder.utf8)) }

        Stub.response = bytes; Stub.lastRequest = nil
        let configuration = URLSessionConfiguration.ephemeral; configuration.protocolClasses = [Stub.self]
        let client = try PlatformClient(baseURL: "https://example.test", session: URLSession(configuration: configuration))
        let remote = try await client.sweepIntercept(sessionID: "session", sweepID: "sweep-3", before: 2, after: 2, durationsSeconds: [2.0, 0.5])
        #expect(Stub.lastRequest?.url?.path == "/api/v1/sessions/session/sweep-intercept")
        #expect(Stub.lastRequest?.httpMethod == "POST")
        #expect(remote == result)
        for bad in [[], [0.0], [-1.0], [86_401.0], [1.0, 1.0], [.nan]] {
            await #expect(throws: (any Error).self) {
                try await client.sweepIntercept(sessionID: "session", sweepID: "sweep-3", before: 2, after: 2, durationsSeconds: bad)
            }
        }
    }

    private func conclusionFixture(threshold: Double? = -97.0) throws -> Data {
        let interceptBytes = try interceptFixture()
        let interceptObj = try #require(JSONSerialization.jsonObject(with: interceptBytes) as? [String: Any])
        var windowDict = try #require(interceptObj["data"] as? [String: Any])
        windowDict.removeValue(forKey: "occupancy")
        let rawInterceptText = String(decoding: interceptBytes, as: UTF8.self)
        // Extract raw data object preserving 9007199254740993
        let windowRaw: String = {
            let marker = "\"data\":"
            guard let start = rawInterceptText.range(of: marker)?.upperBound,
                  let occStart = rawInterceptText.range(of: ",\n    \"occupancy\":") ?? rawInterceptText.range(of: "\"occupancy\":") else {
                return ""
            }
            if rawInterceptText[occStart].hasPrefix(",") {
                return String(rawInterceptText[start..<occStart.lowerBound]) + "\n  }"
            }
            return ""
        }()
        let registeredJSON: String
        let thresholdJSON: String
        if let threshold {
            thresholdJSON = "\(threshold)"
            registeredJSON = """
            {
              "threshold_dbm": \(threshold),
              "comparison": "strictly_greater",
              "exceeding_samples": 6,
              "sample_count": 5,
              "bins_with_exceedance": 3,
              "bins": 3,
              "exceedance_counts": [2, 2, 2],
              "top_bins": [
                {"offset": 0, "frequency_hz": 100, "exceeding": 2, "samples": 5},
                {"offset": 1, "frequency_hz": 101, "exceeding": 2, "samples": 5},
                {"offset": 2, "frequency_hz": 102, "exceeding": 2, "samples": 5}
              ]
            }
            """
        } else {
            thresholdJSON = "null"
            registeredJSON = "null"
        }
        let windowText: String
        if !windowRaw.isEmpty {
            windowText = windowRaw
        } else {
            let serialized = try JSONSerialization.data(withJSONObject: windowDict)
            windowText = String(decoding: serialized, as: UTF8.self).replacingOccurrences(of: "9007199254740992", with: "9007199254740993")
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
        return Data(envelope.utf8)
    }

    @Test func conclusionValidationLosslessExportAndClientEndpoint() async throws {
        for thr: Double? in [-97.0, nil] {
            let bytes = try conclusionFixture(threshold: thr)
            let result = try PlatformObservationConclusion.validatedResponse(bytes)
            #expect(result.thresholdDbm == thr)
            #expect(result.conclusion.method == "window_observation_conclusion")
            #expect((result.conclusion.registered != nil) == (thr != nil))
            let output = try result.exportData()
            let text = String(decoding: output, as: UTF8.self)
            #expect(text.contains("9007199254740993"))
            let envelope = try #require(JSONSerialization.jsonObject(with: output) as? [String: Any])
            #expect(envelope["format"] as? String == "openradioinspector-observation-conclusion")
            #expect(envelope["format_version"] as? Int == 1)

            Stub.response = bytes; Stub.lastRequest = nil
            let configuration = URLSessionConfiguration.ephemeral; configuration.protocolClasses = [Stub.self]
            let client = try PlatformClient(baseURL: "https://example.test", session: URLSession(configuration: configuration))
            let remote = try await client.observationConclusion(
                sessionID: "session", sweepID: "sweep-3", before: 2, after: 2, durationsSeconds: [2.0, 0.5], thresholdDbm: thr
            )
            #expect(Stub.lastRequest?.url?.path == "/api/v1/sessions/session/observation-conclusion")
            #expect(Stub.lastRequest?.httpMethod == "POST")
            #expect(remote == result)
        }
        let bytes = try conclusionFixture(threshold: -97.0)
        let missingAbsence = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: "\"code\": \"absence\"", with: "\"code\": \"other\"")
        #expect(throws: (any Error).self) { try PlatformObservationConclusion.validatedResponse(Data(missingAbsence.utf8)) }
        let nonNullProb = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: "\"detection_probability\": null", with: "\"detection_probability\": 0.5")
        #expect(throws: (any Error).self) { try PlatformObservationConclusion.validatedResponse(Data(nonNullProb.utf8)) }
    }

    private func journalFixture(maxGap: Double? = 2.5) -> Data {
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
                "largest": [
                  {
                    "after_sweep_id": "sweep-1",
                    "before_sweep_id": "sweep-2",
                    "from": "2026-12-07T08:00:01.500000Z",
                    "until": "2026-12-07T08:00:11.500000Z",
                    "seconds": 10.0,
                    "events": []
                  }
                ]
              },
              "not_established": [
                {"code": "selection", "text": "Журнал относится к событиям и свипам, записанным в архив к моменту чтения."},
                {"code": "ether", "text": "Журнал описывает запись, а не эфир."}
              ]
            }
          }
        }
        """
        return Data(envelope.utf8)
    }

    @Test func journalValidationLosslessExportAndClientEndpoint() async throws {
        for gap: Double? in [2.5, nil] {
            let bytes = journalFixture(maxGap: gap)
            let result = try PlatformSessionJournal.validatedResponse(bytes)
            #expect(result.maxGapSeconds == gap)
            #expect(result.journal.method == "archive_session_journal")
            #expect(result.source.recordSha256 == String(repeating: "a", count: 64))
            let output = try result.exportData()
            let text = String(decoding: output, as: UTF8.self)
            #expect(text.contains("9007199254740993"))
            let envelope = try #require(JSONSerialization.jsonObject(with: output) as? [String: Any])
            #expect(envelope["format"] as? String == "openradioinspector-session-journal")
            #expect(envelope["format_version"] as? Int == 1)

            Stub.response = bytes; Stub.lastRequest = nil
            let configuration = URLSessionConfiguration.ephemeral; configuration.protocolClasses = [Stub.self]
            let client = try PlatformClient(baseURL: "https://example.test", session: URLSession(configuration: configuration))
            let remote = try await client.sessionJournal(
                sessionID: "session", streamID: "s", from: nil, until: nil, maxGapSeconds: gap
            )
            #expect(Stub.lastRequest?.url?.path == "/api/v1/sessions/session/session-journal")
            #expect(Stub.lastRequest?.httpMethod == "POST")
            #expect(remote == result)
        }
        let bytes = journalFixture(maxGap: 2.5)
        let missingEther = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: "\"code\": \"ether\"", with: "\"code\": \"other\"")
        #expect(throws: (any Error).self) { try PlatformSessionJournal.validatedResponse(Data(missingEther.utf8)) }
        let badSha = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: String(repeating: "a", count: 64), with: String(repeating: "z", count: 64))
        #expect(throws: (any Error).self) { try PlatformSessionJournal.validatedResponse(Data(badSha.utf8)) }
    }

    private func periodFixture(threshold: Double = -91.0) -> Data {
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
                "largest": [
                  {
                    "after_sweep_id": "sweep-1",
                    "before_sweep_id": "sweep-2",
                    "from": "2026-12-07T08:00:01.500000Z",
                    "until": "2026-12-07T08:00:11.500000Z",
                    "seconds": 10.0
                  }
                ]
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
        return Data(envelope.utf8)
    }

    @Test func periodValidationLosslessExportAndClientEndpoint() async throws {
        let bytes = periodFixture(threshold: -91.0)
        let result = try PlatformPeriodConclusion.validatedResponse(bytes)
        #expect(result.thresholdDbm == -91.0)
        #expect(result.durationsSeconds == [0.5, 2.0])
        #expect(result.conclusion.method == "archive_period_observation_conclusion")
        #expect(result.source.recordSha256 == String(repeating: "c", count: 64))
        let output = try result.exportData()
        let text = String(decoding: output, as: UTF8.self)
        #expect(text.contains("9007199254740993"))
        let envelope = try #require(JSONSerialization.jsonObject(with: output) as? [String: Any])
        #expect(envelope["format"] as? String == "openradioinspector-period-conclusion")
        #expect(envelope["format_version"] as? Int == 1)

        Stub.response = bytes; Stub.lastRequest = nil
        let configuration = URLSessionConfiguration.ephemeral; configuration.protocolClasses = [Stub.self]
        let client = try PlatformClient(baseURL: "https://example.test", session: URLSession(configuration: configuration))
        let remote = try await client.periodConclusion(
            sessionID: "session", thresholdDbm: -91.0, durationsSeconds: [2.0, 0.5], streamID: "s", from: nil, until: "2026-12-07T09:00:00Z"
        )
        #expect(Stub.lastRequest?.url?.path == "/api/v1/sessions/session/period-conclusion")
        #expect(Stub.lastRequest?.httpMethod == "POST")
        #expect(remote == result)

        let missingAbsence = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: "\"code\": \"absence\"", with: "\"code\": \"other\"")
        #expect(throws: (any Error).self) { try PlatformPeriodConclusion.validatedResponse(Data(missingAbsence.utf8)) }
        let nonNullProb = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: "\"detection_probability\": null", with: "\"detection_probability\": 0.5")
        #expect(throws: (any Error).self) { try PlatformPeriodConclusion.validatedResponse(Data(nonNullProb.utf8)) }
        let badSha = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: String(repeating: "c", count: 64), with: String(repeating: "z", count: 64))
        #expect(throws: (any Error).self) { try PlatformPeriodConclusion.validatedResponse(Data(badSha.utf8)) }
    }

    private func dossierFixture(frequency: Int64 = 100_100_000, threshold: Double = -91.0, maxGap: Double? = nil) -> Data {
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
        return Data(envelope.utf8)
    }

    @Test func dossierValidationLosslessExportAndClientEndpoint() async throws {
        for gap: Double? in [nil, 2.5] {
            let bytes = dossierFixture(frequency: 100_100_000, threshold: -91.0, maxGap: gap)
            let result = try PlatformCandidateDossier.validatedResponse(bytes)
            #expect(result.frequencyHz == 100_100_000)
            #expect(result.thresholdDbm == -91.0)
            #expect(result.maxGapSeconds == gap)
            #expect(result.dossier.method == "archive_candidate_dossier")
            #expect(result.source.recordSha256 == String(repeating: "d", count: 64))
            let output = try result.exportData()
            let text = String(decoding: output, as: UTF8.self)
            #expect(text.contains("9007199254740993"))
            let envelope = try #require(JSONSerialization.jsonObject(with: output) as? [String: Any])
            #expect(envelope["format"] as? String == "openradioinspector-candidate-dossier")
            #expect(envelope["format_version"] as? Int == 1)

            Stub.response = bytes; Stub.lastRequest = nil
            let configuration = URLSessionConfiguration.ephemeral; configuration.protocolClasses = [Stub.self]
            let client = try PlatformClient(baseURL: "https://example.test", session: URLSession(configuration: configuration))
            let remote = try await client.candidateDossier(
                sessionID: "session", frequencyHz: 100_100_000, thresholdDbm: -91.0,
                streamID: "s", from: nil, until: "2026-12-07T09:00:00Z", maxGapSeconds: gap
            )
            #expect(Stub.lastRequest?.url?.path == "/api/v1/sessions/session/candidate-dossier")
            #expect(Stub.lastRequest?.httpMethod == "POST")
            #expect(remote == result)
        }
        let bytes = dossierFixture()
        let missingAbsence = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: "\"code\": \"absence\"", with: "\"code\": \"other\"")
        #expect(throws: (any Error).self) { try PlatformCandidateDossier.validatedResponse(Data(missingAbsence.utf8)) }
        let badSha = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: String(repeating: "d", count: 64), with: String(repeating: "z", count: 64))
        #expect(throws: (any Error).self) { try PlatformCandidateDossier.validatedResponse(Data(badSha.utf8)) }
    }

    private func baselineFixture(increase: Double = 6.0) -> Data {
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
                  "bins": [
                    {
                      "offset": 0,
                      "frequency_hz": 100000000,
                      "baseline_dbm": -90.0,
                      "exceeding": 2,
                      "samples": 3,
                      "increase_db": 35.0,
                      "level_dbm": -55.0,
                      "sweep_id": "sweep-4",
                      "first_at": "2026-12-07T08:00:12Z",
                      "last_at": "2026-12-07T08:00:13Z"
                    }
                  ]
                }
              ],
              "registered": {
                "increase_db": \(increase),
                "comparison": "at_least",
                "exceeding_samples": 2,
                "samples": 9,
                "runs_compared": 1,
                "runs_without_baseline": 0
              },
              "peak": {
                "offset": 0,
                "frequency_hz": 100000000,
                "baseline_dbm": -90.0,
                "exceeding": 2,
                "samples": 3,
                "increase_db": 35.0,
                "level_dbm": -55.0,
                "sweep_id": "sweep-4",
                "first_at": "2026-12-07T08:00:12Z",
                "last_at": "2026-12-07T08:00:13Z",
                "run": 1
              },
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
        return Data(envelope.utf8)
    }

    @Test func baselineValidationLosslessExportAndClientEndpoint() async throws {
        let bytes = baselineFixture(increase: 6.0)
        let result = try PlatformArchiveBaseline.validatedResponse(bytes)
        #expect(result.increaseDb == 6.0)
        #expect(result.difference.method == "archive_baseline_difference")
        #expect(result.source.baselineSha256 == String(repeating: "f", count: 64))
        let output = try result.exportData()
        let text = String(decoding: output, as: UTF8.self)
        #expect(text.contains("9007199254740993"))
        let envelope = try #require(JSONSerialization.jsonObject(with: output) as? [String: Any])
        #expect(envelope["format"] as? String == "openradioinspector-baseline-difference")
        #expect(envelope["format_version"] as? Int == 1)

        Stub.response = bytes; Stub.lastRequest = nil
        let configuration = URLSessionConfiguration.ephemeral; configuration.protocolClasses = [Stub.self]
        let client = try PlatformClient(baseURL: "https://example.test", session: URLSession(configuration: configuration))
        let remote = try await client.archiveBaseline(
            sessionID: "session", increaseDb: 6.0, streamID: "s",
            baselineFrom: nil, baselineUntil: "2026-12-07T08:00:12Z", from: nil, until: nil
        )
        #expect(Stub.lastRequest?.url?.path == "/api/v1/sessions/session/archive-baseline")
        #expect(Stub.lastRequest?.httpMethod == "POST")
        #expect(remote == result)

        let missingPolluted = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: "\"code\": \"polluted\"", with: "\"code\": \"other\"")
        #expect(throws: (any Error).self) { try PlatformArchiveBaseline.validatedResponse(Data(missingPolluted.utf8)) }
        let badSha = String(decoding: bytes, as: UTF8.self)
            .replacingOccurrences(of: String(repeating: "f", count: 64), with: String(repeating: "z", count: 64))
        #expect(throws: (any Error).self) { try PlatformArchiveBaseline.validatedResponse(Data(badSha.utf8)) }
    }
}
