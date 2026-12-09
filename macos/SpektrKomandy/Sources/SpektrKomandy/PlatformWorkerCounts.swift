import Foundation

/// Bounded node-wide worker aggregate served by `/api/v1/workers/counts`
/// when `/api/v1/workers` exceeds the 1,000-session summary ceiling (`HTTP 413`).
public struct PlatformWorkerCounts: Decodable, Equatable, Sendable {
    public let sessions: Int
    public let workers: Int
    public let alive: Int
    public let states: [String: Int]

    public init(sessions: Int, workers: Int, alive: Int, states: [String: Int]) {
        self.sessions = sessions
        self.workers = workers
        self.alive = alive
        self.states = states
    }

    public func validated() throws -> Self {
        guard sessions >= 0, workers >= 0, alive >= 0, alive <= workers,
              states.count <= 32 else {
            throw PlatformError.invalidResponse("Некорректная сводка исполнителей узла")
        }
        var total = 0
        for (state, count) in states {
            guard !state.isEmpty, count >= 0 else {
                throw PlatformError.invalidResponse("Некорректное состояние в сводке исполнителей узла")
            }
            let (next, overflow) = total.addingReportingOverflow(count)
            guard !overflow else {
                throw PlatformError.invalidResponse("Переполнение счётчика исполнителей узла")
            }
            total = next
        }
        guard total == workers else {
            throw PlatformError.invalidResponse("Сумма состояний исполнителей не совпадает с общим числом")
        }
        return self
    }
}

public enum PlatformNodeWorkerSummary: Equatable, Sendable {
    case workers([PlatformWorker])
    case counts(PlatformWorkerCounts)

    public var totalWorkers: Int {
        switch self {
        case .workers(let rows): return rows.count
        case .counts(let counts): return counts.workers
        }
    }

    public var aliveWorkers: Int {
        switch self {
        case .workers(let rows): return rows.filter(\.alive).count
        case .counts(let counts): return counts.alive
        }
    }

    public var stateCounts: [String: Int] {
        switch self {
        case .workers(let rows):
            var totals: [String: Int] = [:]
            for worker in rows {
                totals[worker.state, default: 0] += 1
            }
            return totals
        case .counts(let counts):
            return counts.states
        }
    }
}

extension PlatformClient {
    public func workerCounts() async throws -> PlatformWorkerCounts {
        let counts: PlatformWorkerCounts = try await get("/workers/counts")
        return try counts.validated()
    }

    /// Reads `/api/v1/workers` and falls back to `/api/v1/workers/counts` strictly on
    /// `HTTP 413 worker_summary_limit_exceeded`. Other errors (including `HTTP 503`) fail closed.
    public func nodeWorkerSummary() async throws -> PlatformNodeWorkerSummary {
        do {
            let workers: [PlatformWorker] = try await get("/workers")
            return .workers(workers)
        } catch let PlatformError.http(status, code, _)
            where status == 413 && code == "worker_summary_limit_exceeded" {
            return .counts(try await workerCounts())
        }
    }
}
