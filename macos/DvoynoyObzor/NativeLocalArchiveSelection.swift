import Foundation
import SpektrKomandy

/// Only the personal Mac's verified supervisor may supply a host path for display.
enum NativeLocalArchiveSelection {
    private struct Marker: Decodable {
        let version: Int
        let id: String
        let directory: String?
    }

    static func directory(node: URL, location: MonitoringValue) -> String? {
        guard location["storage_id"].text == "node-archive", location["relocation"].text == "local-supervisor",
              location["database"].text == "sessions.sqlite3" else { return nil }
        if location["label"].text == "Архив узла" { return node.path }
        guard location["label"].text == "Выбранная папка архива узла",
              let selected = marker(at: node.appendingPathComponent(".ori-runtime/archive-location.json")),
              let path = selected.directory, path.hasPrefix("/"), selected.id.utf8.count == 64 else { return nil }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        guard let owner = marker(at: directory.appendingPathComponent(".ori-runtime/archive-owner.json")),
              owner.id == selected.id else { return nil }
        return path
    }

    private static func marker(at url: URL) -> Marker? {
        guard let metadata = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey]),
              metadata.isRegularFile == true, metadata.isSymbolicLink != true,
              let file = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? file.close() }
        guard let bytes = try? file.read(upToCount: 8193), bytes.count <= 8192,
              let marker = try? JSONDecoder().decode(Marker.self, from: bytes), marker.version == 1 else { return nil }
        return marker
    }
}
