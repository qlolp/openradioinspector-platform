import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Testing
@testable import SpektrKomandy

@Suite(.serialized)
struct DutyEvidenceTests {

    final class ProtocolStub: URLProtocol, @unchecked Sendable {
        nonisolated(unsafe) static var handler: ((URLRequest) throws -> Data)?
        override class func canInit(with request: URLRequest) -> Bool { true }
        override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
        override func startLoading() {
            do {
                let data = try Self.handler?(request) ?? Data()
                let response = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
                client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: data)
                client?.urlProtocolDidFinishLoading(self)
            } catch { client?.urlProtocol(self, didFailWithError: error) }
        }
        override func stopLoading() {}
    }

    @Test func usesExactScopeToReadAnEscapedArchivedSource() async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ProtocolStub.self]
        let transport = URLSession(configuration: configuration)
        defer { transport.invalidateAndCancel(); ProtocolStub.handler = nil }
        let client = try PlatformClient(baseURL: "http://127.0.0.1:8770", session: transport)
        let href = "/api/v1/sessions/%D0%B0%2Fone/streams/rf/duty-source/observation/raw%2F%23"
        ProtocolStub.handler = { request in
            let requestURL = try #require(request.url)
            let url = try #require(URLComponents(url: requestURL, resolvingAgainstBaseURL: false))
            #expect(request.httpMethod == "GET")
            if url.percentEncodedPath.hasSuffix("/duty-evidence") {
                #expect(url.percentEncodedPath == "/api/v1/sessions/%D0%B0%2Fone/duty-evidence")
                #expect(url.queryItems?.first(where: { $0.name == "frequency_hz" })?.value == "433010000")
                #expect(url.queryItems?.first(where: { $0.name == "at" })?.value == "2026-01-01T00:01:37.000000Z")
                return envelope(report(href: href, session: "а/one"))
            }
            #expect(url.percentEncodedPath == href)
            return envelope("""
                {"id":"raw/#","session_id":"а/one","stream_id":"rf",
                 "interval":{"started_at":"2026-01-01T00:01:36.000000Z","ended_at":"2026-01-01T00:01:37.000000Z"},
                 "frequency_hz":433010000,"mode":"FM","level_unit":"s_meter_count","level":7,
                 "metadata":{"raw_receiver_status":"RX VFA RF0433.01000 ST010.00 MD0F0 LM70"}}
                """)
        }
        let evidence = try await client.dutyEvidence(sessionID: "а/one", at: "2026-01-01T01:01:37+01:00", frequencyHz: 433_010_000)
        #expect(evidence.classification == .observed)
        #expect(evidence.analysisDeferral == nil)
        #expect(!evidence.analysisDeferredForAcquisition)
        #expect(evidence.sources.first?.quality == .measured)
        let row = try #require(evidence.sources.first)
        #expect(row.physicalProfile?.firmware == "2504A")
        #expect(evidence.acquisitionTiming == nil)
        #expect(row.smallerIsStronger)
        let source = try await client.dutyOriginal(sessionID: evidence.sessionId, source: row)
        #expect(source["frequency_hz"].integer == 433_010_000)
        #expect(source["level_unit"].text == "s_meter_count")
        #expect(source["metadata"]["raw_receiver_status"].text.hasSuffix("LM70"))
    }

    @Test func hostTimingUsesTheMicrosecondsFromTheCore() throws {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let fixture = report(href: "", session: "s").replacingOccurrences(
            of: #""alert":false"#,
            with: #""alert":false,"acquisition_timing":{"gap_us":123,"midpoint_spread_us":24567}"#
        )
        let evidence = try decoder.decode(PlatformDutyEvidence.self, from: Data(fixture.utf8))
        #expect(evidence.acquisitionTiming?.gapUs == 123)
        #expect(evidence.acquisitionTiming?.midpointSpreadUs == 24567)
    }

    @Test func mismatchedAndOffOriginTargetsNeverOpen() async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ProtocolStub.self]
        let transport = URLSession(configuration: configuration)
        defer { transport.invalidateAndCancel(); ProtocolStub.handler = nil }
        let client = try PlatformClient(baseURL: "http://127.0.0.1:8770", session: transport)
        ProtocolStub.handler = { request in
            #expect(request.url?.path.hasSuffix("/duty-evidence") == true)
            return envelope(report(href: "https://other.invalid/duty-source/observation/raw%2F%23", session: "s"))
        }
        await #expect(throws: PlatformError.self) {
            try await client.dutyEvidence(sessionID: "s", at: nil, frequencyHz: nil)
        }
    }

    @Test(arguments: ["deferred_acquisition_pressure", "deferred_analysis_busy"])
    func deferredAnalysisKeepsTheCommittedOriginalVisible(_ state: String) async throws {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ProtocolStub.self]
        let transport = URLSession(configuration: configuration)
        defer { transport.invalidateAndCancel(); ProtocolStub.handler = nil }
        let client = try PlatformClient(baseURL: "http://127.0.0.1:8770", session: transport)
        ProtocolStub.handler = { request in
            #expect(request.url?.query == nil)
            let source = "/api/v1/sessions/s/streams/rf/duty-source/observation/raw%2F%23"
            if request.url?.path.hasSuffix("/duty-evidence") != true {
                let requestURL = try #require(request.url)
                let parts = try #require(URLComponents(url: requestURL, resolvingAgainstBaseURL: false))
                #expect(request.httpMethod == "GET")
                #expect(parts.percentEncodedPath == source)
                return envelope("""
                    {"id":"raw/#","session_id":"s","stream_id":"rf","level_unit":"s_meter_count","level":7,
                     "interval":{"started_at":"2026-01-01T00:01:36.000000Z","ended_at":"2026-01-01T00:01:37.000000Z"}}
                    """)
            }
            let reply = report(href: source, session: "s").replacingOccurrences(
                of: #""classification":"observed""#,
                with: #""classification":"insufficient_evidence","analysis_state":"\#(state)","evidence_source":"live_committed_heads""#
            )
            return envelope(reply)
        }
        let evidence = try await client.dutyEvidence(sessionID: "s")
        #expect(evidence.analysisDeferral == (state == "deferred_analysis_busy" ? .analysisBusy : .acquisitionPressure))
        #expect(evidence.analysisDeferredForAcquisition == (state == "deferred_acquisition_pressure"))
        #expect(evidence.evidenceSource == "live_committed_heads")
        #expect(evidence.classification == .insufficientEvidence)
        #expect(evidence.sources.first?.quality == .measured)
        #expect(evidence.sources.first?.sourceId == "raw/#")
        let row = try #require(evidence.sources.first)
        #expect(!row.candidate)
        let original = try await client.dutyOriginal(sessionID: "s", source: row)
        #expect(original["level_unit"].text == row.levelUnit)
        #expect(original["level"].integer == 7)
    }
}

private func envelope(_ data: String) -> Data {
    Data("{\"contract\":\"openradioinspector-platform\",\"contract_version\":1,\"data\":\(data)}".utf8)
}

private func report(href: String, session: String) -> String {
    """
    {"schema_version":1,"session_id":"\(session)","plan":"crosscheck","as_of":"2026-01-01T00:01:37.000000Z",
     "frequency_hz":433010000,"classification":"observed","alert":false,
     "sources":[{"stream_id":"rf","device":"AR-DV1","role":"receiver","level_unit":"s_meter_count",
                 "source_kind":"observation","source_id":"raw/#","source_href":"\(href)",
                 "interval":{"started_at":"2026-01-01T00:01:36.000000Z","ended_at":"2026-01-01T00:01:37.000000Z"},
                 "frequency_hz":433010000,"level":7,"coverage":"measured","quality":"measured","candidate":false,
                 "age_seconds":0,"smaller_is_stronger":true,"simulated":false,
                 "physical_profile":{"profile":"ardv1-monitor-v1","firmware":"2504A","mode":"FM"}}]}
    """
}
