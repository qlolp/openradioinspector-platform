import Foundation
import XCTest
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

@testable import SpektrKomandy

final class WorkerCountsTests: XCTestCase {
    private var sessions: [URLSession] = []

    override func tearDown() {
        for session in sessions { session.finishTasksAndInvalidate() }
        sessions.removeAll()
        Stub.handler = nil
        super.tearDown()
    }

    final class Stub: URLProtocol {
        static var handler: ((URLRequest) throws -> (HTTPURLResponse, Data))?

        override class func canInit(with request: URLRequest) -> Bool { true }
        override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
        override func startLoading() {
            do {
                guard let (response, data) = try Self.handler?(bufferedTestRequest(request)) else {
                    throw PlatformError.connection("Нет заглушки")
                }
                client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
                client?.urlProtocol(self, didLoad: data)
                client?.urlProtocolDidFinishLoading(self)
            } catch {
                client?.urlProtocol(self, didFailWithError: error)
            }
        }
        override func stopLoading() {}
    }

    private func makeClient(
        handler: @escaping (URLRequest) throws -> (HTTPURLResponse, Data)
    ) throws -> PlatformClient {
        Stub.handler = handler
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [Stub.self]
        let session = URLSession(configuration: configuration)
        sessions.append(session)
        return try PlatformClient(baseURL: "https://example.test/api/v1", session: session)
    }

    private func http(_ url: URL, status: Int = 200) -> HTTPURLResponse {
        HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: nil)!
    }

    private func ok(_ data: String) -> Data {
        Data("{\"contract\":\"openradioinspector-platform\",\"contract_version\":1,\"data\":\(data)}".utf8)
    }

    private func err(code: String, message: String) -> Data {
        Data("{\"contract\":\"openradioinspector-platform\",\"contract_version\":1,\"error\":{\"code\":\"\(code)\",\"message\":\"\(message)\"}}".utf8)
    }

    func testNodeWorkerSummaryReturnsDirectWorkersWithin1000SessionBound() async throws {
        var paths: [String] = []
        let api = try makeClient { request in
            let url = try XCTUnwrap(request.url)
            paths.append(url.path)
            XCTAssertEqual(url.path, "/api/v1/workers")
            return (
                self.http(url),
                self.ok("""
                [{"stream_id":"st-1","state":"running","alive":true,"measurements":12}]
                """)
            )
        }
        let summary = try await api.nodeWorkerSummary()
        XCTAssertEqual(paths, ["/api/v1/workers"])
        XCTAssertEqual(summary.totalWorkers, 1)
        XCTAssertEqual(summary.aliveWorkers, 1)
        XCTAssertEqual(summary.stateCounts, ["running": 1])
    }

    func testNodeWorkerSummaryFallsBackToWorkerCountsOn413LimitExceeded() async throws {
        var paths: [String] = []
        let api = try makeClient { request in
            let url = try XCTUnwrap(request.url)
            paths.append(url.path)
            if url.path == "/api/v1/workers" {
                return (
                    self.http(url, status: 413),
                    self.err(
                        code: "worker_summary_limit_exceeded",
                        message: "Global worker summary exceeded 1000 sessions"
                    )
                )
            }
            XCTAssertEqual(url.path, "/api/v1/workers/counts")
            return (
                self.http(url),
                self.ok("""
                {"sessions":1001,"workers":3,"alive":2,"states":{"running":2,"stopped":1}}
                """)
            )
        }
        let summary = try await api.nodeWorkerSummary()
        XCTAssertEqual(paths, ["/api/v1/workers", "/api/v1/workers/counts"])
        XCTAssertEqual(
            summary,
            .counts(PlatformWorkerCounts(sessions: 1001, workers: 3, alive: 2, states: ["running": 2, "stopped": 1]))
        )
        XCTAssertEqual(summary.aliveWorkers, 2)
        XCTAssertEqual(summary.totalWorkers, 3)
    }

    func testNodeWorkerSummaryFailsClosedOn503QueueFullAndMalformedCounts() async throws {
        var paths: [String] = []
        let overloaded = try makeClient { request in
            let url = try XCTUnwrap(request.url)
            paths.append(url.path)
            return (self.http(url, status: 503), self.err(code: "device_queue_full", message: "Maximum live workers reached"))
        }
        do {
            _ = try await overloaded.nodeWorkerSummary()
            XCTFail("Expected HTTP 503 to fail closed without fallback")
        } catch let PlatformError.http(status, code, _) {
            XCTAssertEqual(status, 503)
            XCTAssertEqual(code, "device_queue_full")
        }
        XCTAssertEqual(paths, ["/api/v1/workers"])

        let inconsistent = PlatformWorkerCounts(sessions: 1005, workers: 2, alive: 3, states: ["running": 2])
        XCTAssertThrowsError(try inconsistent.validated())
        let mismatchedSum = PlatformWorkerCounts(sessions: 1005, workers: 4, alive: 1, states: ["running": 1, "stopped": 1])
        XCTAssertThrowsError(try mismatchedSum.validated())
    }
}
