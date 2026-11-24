import Foundation
import SpektrKomandy

/// Evidence belongs to the selected stream worker. The session can stay open across retries.
struct NativeRFExplorerReception {
    enum Phase: Equatable {
        case unconfirmed, opening, portOpen, responded, waiting, recording, stale, stopping, stopped, failed
    }

    let phase: Phase
    let firstUTC: String?
    let lastUTC: String?
    let lastAge: TimeInterval?
    let detail: String?
    let receivedReply: Bool

    static func preflightWorker(_ value: MonitoringValue) -> PlatformWorker? {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        guard let bytes = try? JSONEncoder().encode(value) else { return nil }
        return try? decoder.decode(PlatformWorker.self, from: bytes)
    }

    init(worker: PlatformWorker?, current: Bool, opening: Bool, startError: String?,
         displayStale: Bool, now: Date, freshness: TimeInterval, firstObservedUTC: String? = nil) {
        let empty = worker?.measurements == 0
        firstUTC = empty ? nil : (worker?.firstCommittedMeasurementAt ?? firstObservedUTC).flatMap { try? PlatformTimestamp($0).canonicalUTC }
        let last = empty ? nil : worker?.lastMeasurementAt.flatMap { try? PlatformTimestamp($0) }
        lastUTC = last?.canonicalUTC
        lastAge = last.map { now.timeIntervalSince1970 - Double($0.utcMicroseconds) / 1_000_000 }
        let readback = worker?.current
        receivedReply = current && worker?.alive == true && readback?.closed == false &&
            readback?.profileVerified == true && readback?.settingsReadback == true

        guard current else { phase = .unconfirmed; detail = nil; return }
        guard let worker, worker.alive else {
            if opening { phase = .opening; detail = nil; return }
            let failed = startError != nil || worker?.state == "error" || worker?.state == "degraded" ||
                worker?.current?.restartRequired == true || (worker?.consecutiveErrors ?? 0) > 0
            phase = failed ? .failed : (worker == nil ? .unconfirmed : .stopped)
            detail = failed ? startError ?? worker?.lastError : nil
            return
        }
        if worker.stopping == true {
            phase = .stopping
        } else if worker.state == "error" || worker.state == "degraded" ||
                    readback?.closed == true || readback?.restartRequired == true || (worker.consecutiveErrors ?? 0) > 0 {
            phase = .failed
        } else if worker.state == "connecting" || worker.state == "ready" {
            if readback?.profileVerified == true && readback?.settingsReadback == true { phase = .responded }
            else if readback?.closed == false { phase = .portOpen }
            else { phase = .opening }
        } else if worker.state == "running" {
            if worker.measurements == 0 { phase = .waiting }
            else if let lastAge, (worker.measurements ?? 0) > 0 {
                phase = displayStale || !(-1...freshness).contains(lastAge) ? .stale : .recording
            } else { phase = .unconfirmed }
        } else { phase = .unconfirmed }
        // A recovered worker can retain an earlier error in its diagnostic history.
        detail = phase == .failed ? worker.lastError ?? startError : nil
    }

    var title: String {
        switch phase {
        case .unconfirmed: "Состояние приёма не подтверждено"
        case .opening: "Открытие порта"
        case .portOpen: "Порт открыт · ожидание ответа прибора"
        case .responded: "Прибор ответил"
        case .waiting: receivedReply ? "Прибор ответил · ожидаем первый свип" : "Ожидаем первый свип"
        case .recording: "Идёт запись"
        case .stale: "Новых свипов нет · данные устарели"
        case .stopping: "Завершается приём"
        case .stopped: "Приём остановлен"
        case .failed: "Ошибка приёма"
        }
    }

    var recovery: String? {
        guard phase == .failed else { return nil }
        let message = detail?.lowercased() ?? ""
        if ["archive", "quota", "storage", "disk", "архив"].contains(where: message.contains) {
            return "Проверьте место в папке архива и повторите приём."
        }
        if ["busy", "belongs to another", "принадлежит", "занят"].contains(where: message.contains) {
            return "Освободите выбранный USB-порт и повторите приём."
        }
        return "Проверьте подключение RF Explorer и выбранный USB-порт, затем повторите приём."
    }
}
