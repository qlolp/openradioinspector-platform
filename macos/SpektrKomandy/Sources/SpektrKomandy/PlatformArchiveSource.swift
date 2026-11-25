import Foundation

enum PlatformArchiveSourceKind: String { case sweep, observation }

private struct ArchiveSourceLocations: Decodable {
    enum Status: String, Decodable {
        case located, ambiguous = "ambiguous_source", notFound = "not_found", unavailable = "catalog_unavailable"
    }

    struct Location: Decodable {
        let node, streamId, startedAt, endedAt, utcDay, sha256, volumeId, volumeLabel: String
        let restoredRegistered: Bool?

        var valid: Bool {
            guard let start = try? PlatformTimestamp(startedAt), let end = try? PlatformTimestamp(endedAt),
                  start <= end, utcDay.utf8.count == 10, start.canonicalUTC.hasPrefix(utcDay + "T"),
                  UUID(uuidString: volumeId) != nil, sha256.utf8.count == 64,
                  sha256.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return false }
            return [volumeLabel, node].allSatisfy {
                (1...256).contains($0.utf8.count) && !$0.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains)
            }
        }
    }
    let sessionId, kind, sourceId: String
    let status: Status
    let locations: [Location]
    let truncated: Bool
}

extension PlatformClient {
    /// A live/archive GET can be absent after the working archive is transferred. Only a verified
    /// registered restore can supply sample values. The volume catalog supplies retrieval instructions.
    func readArchiveSource<Value: Decodable>(sessionID: String, streamID: String, kind: PlatformArchiveSourceKind,
                                             sourceID: String, locateMissing: Bool,
                                             validate: ((Data) throws -> Void)? = nil,
                                             read: () async throws -> Value) async throws -> Value {
        do { return try await read() }
        catch let original as PlatformError {
            guard locateMissing, case .http(status: 404, code: let code, message: _) = original,
                  code == "not_found" || code == kind.rawValue + "_not_found" else { throw original }
            try Task.checkCancellation()
            guard (try? await workbenchFeatures())?.contains("archive_source_locations") == true else { throw original }
        }

        let path = "/sessions/\(Self.segment(sessionID))/archive/"
        let query = [URLQueryItem(name: "kind", value: kind.rawValue), URLQueryItem(name: "source_id", value: sourceID)]
        let result: ArchiveSourceLocations = try await get(path + "locations", query: query)
        guard PlatformExactID.same(result.sessionId, sessionID), PlatformExactID.same(result.sourceId, sourceID),
              result.kind == kind.rawValue, result.locations.count <= 16,
              (result.status == .located || result.status == .ambiguous) == !result.locations.isEmpty,
              result.locations.allSatisfy(\.valid) else {
            throw PlatformError.invalidResponse("Ответ каталога не соответствует выбранному исходнику.")
        }
        if result.status == .unavailable {
            throw PlatformError.invalidResponse("Исходника нет в рабочей базе. Проверьте доступ к каталогу истории на узле.")
        }
        let copies = result.locations.filter { PlatformExactID.same($0.streamId, streamID) }
        if result.status == .ambiguous || result.truncated {
            let candidates = copies.map { "\($0.node) · \($0.volumeLabel) (\($0.volumeId)) · \($0.utcDay) UTC · SHA-256 \($0.sha256)" }
            let reason = result.status == .ambiguous ? "Несколько узлов сохранили разные измерения с этим ID." : "Получена только часть результатов каталога."
            throw PlatformError.invalidResponse(([reason + " Сверьте узел события и исходник в локальном каталоге."] + candidates).joined(separator: "\n"))
        }
        guard let first = copies.first else {
            throw PlatformError.invalidResponse("Исходника нет в рабочей базе. Каталог узла не сообщает том для этой записи.")
        }
        var checked = Set<String>()
        var failedVerification = false
        for copy in copies where copy.restoredRegistered == true && checked.insert(copy.sha256).inserted {
            try Task.checkCancellation()
            do {
                return try await get(path + "original", query: query + [.init(name: "segment_sha256", value: copy.sha256)],
                                     validateResponse: validate)
            } catch let error as PlatformError {
                // An operator may have removed a registered file since the catalog was read.
                guard case .http(let status, let code, _) = error else { throw error }
                if status == 409, code == "ambiguous_archived_source" {
                    throw PlatformError.invalidResponse("Каталог изменился. Несколько узлов сохранили разные измерения с этим ID. Откройте исходник снова, чтобы сверить узлы и тома.")
                }
                if status == 413 {
                    throw PlatformError.invalidResponse("Исходник превышает лимит ответа узла. Откройте запись \(sourceID) в восстановленном архиве за \(copy.utcDay) UTC на узле «\(copy.node)».\nSHA-256 \(copy.sha256)")
                }
                guard status == 404 || status == 409 else { throw error }
                failedVerification = failedVerification || status == 409
            }
        }
        let reason = failedVerification ? "Восстановленная копия не прошла проверку. " : ""
        throw PlatformError.invalidResponse(reason + "Подключите том «\(first.volumeLabel)» к узлу «\(first.node)». Восстановите и зарегистрируйте архив за \(first.utcDay) UTC, затем откройте исходник снова.\nТом \(first.volumeId) · SHA-256 \(first.sha256)")
    }
}
