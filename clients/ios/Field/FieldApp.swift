import Foundation
import SpektrKomandy
import SwiftUI
import UniformTypeIdentifiers

extension UTType {
    static let oriField = UTType(exportedAs: "org.openradioinspector.orifield", conformingTo: .zip)
}

@main
struct FieldApp: App {
    var body: some Scene { WindowGroup { FieldHome() } }
}

/// Foundation allows cancellation of a pending coordination from another thread.
private final class FieldReadCoordinator: @unchecked Sendable {
    let coordinator = NSFileCoordinator()
    private let lock = NSLock()
    private var cancelled = false

    func cancel() {
        lock.withLock { cancelled = true }
        coordinator.cancel()
    }

    func checkCancellation() throws {
        if lock.withLock({ cancelled }) { throw CancellationError() }
        try Task.checkCancellation()
    }
}

private final class FieldFileAccess: Sendable {
    private let url: URL
    private let scoped: Bool

    init(_ url: URL) {
        self.url = url
        scoped = url.startAccessingSecurityScopedResource()
    }

    deinit { if scoped { url.stopAccessingSecurityScopedResource() } }
}

final class FieldFile: Sendable {
    let document: PlatformFieldDocument
    private let access: FieldFileAccess

    static func open(_ url: URL) async throws -> FieldFile {
        let read = FieldReadCoordinator()
        return try await withTaskCancellationHandler {
            try await withThrowingTaskGroup(of: FieldFile.self) { group in
                group.addTask(priority: .userInitiated) { try FieldFile(url: url, read: read) }
                guard let result = try await group.next() else { throw CancellationError() }
                try Task.checkCancellation()
                return result
            }
        } onCancel: { read.cancel() }
    }

    private init(url: URL, read: FieldReadCoordinator) throws {
        try read.checkCancellation()
        guard url.isFileURL, url.pathExtension.lowercased() == "orifield" else {
            throw CocoaError(.fileReadUnsupportedScheme)
        }
        access = FieldFileAccess(url)
        var coordinationError: NSError?
        var result: Result<PlatformFieldDocument, Error>?
        read.coordinator.coordinate(readingItemAt: url, options: .withoutChanges, error: &coordinationError) { source in
            result = Result { try PlatformFieldDocument(opening: source, checkCancellation: read.checkCancellation) }
        }
        try read.checkCancellation()
        if let coordinationError { throw coordinationError }
        guard let result else { throw CocoaError(.fileReadUnknown) }
        document = try result.get()
    }
}

private struct ArchiveRequest: Identifiable {
    let id = UUID()
    let url: URL
    let demo: Bool
}

private enum FieldInformation: String, Hashable {
    case privacy, support

    var title: String { self == .privacy ? "Конфиденциальность" : "Поддержка" }
    private static let site: URL? = {
        guard let file = Bundle.main.url(forResource: "public-site", withExtension: "txt"),
              let text = try? String(contentsOf: file, encoding: .utf8),
              let url = URL(string: text.trimmingCharacters(in: .whitespacesAndNewlines)),
              url.scheme == "https", url.host != nil else { return nil }
        return url
    }()

    var publicURL: URL? {
        Self.site?.appendingPathComponent("field", isDirectory: true).appendingPathComponent(rawValue, isDirectory: true)
    }

}

private struct FieldInformationView: View {
    @State var page: FieldInformation

    private enum ParagraphPart {
        case text(AttributedString)
        case documentLink(String, URL, FieldInformation)
    }

    private func parts(_ markdown: String) -> [ParagraphPart] {
        let text = (try? AttributedString(markdown: markdown)) ?? AttributedString(markdown)
        var result: [ParagraphPart] = []
        var start = text.startIndex
        for (url, range) in text.runs[\.link] {
            guard let url, let target = [FieldInformation.privacy, .support].first(where: {
                url == $0.publicURL || url.relativeString == "\($0.rawValue).md"
            }) else { continue }
            if start < range.lowerBound {
                result.append(.text(AttributedString(text[start..<range.lowerBound])))
            }
            result.append(.documentLink(String(text[range].characters), url, target))
            start = range.upperBound
        }
        if start < text.endIndex {
            result.append(.text(AttributedString(text[start..<text.endIndex])))
        }
        return result
    }

    private func paragraphView(_ markdown: String) -> some View {
        let items = parts(markdown)
        return VStack(alignment: .leading, spacing: 4) {
            ForEach(items.indices, id: \.self) { index in
                switch items[index] {
                case .text(let text):
                    Text(text).textSelection(.enabled)
                case let .documentLink(label, url, target):
                    Link(destination: url) {
                        Text(verbatim: label)
                            .frame(maxWidth: .infinity, minHeight: 44, alignment: .leading)
                            .contentShape(Rectangle())
                    }
                    .environment(\.openURL, OpenURLAction { _ in
                        page = target
                        return .handled
                    })
                }
            }
        }
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if let url = Bundle.main.url(forResource: page.rawValue, withExtension: "md"),
                   let text = try? String(contentsOf: url, encoding: .utf8) {
                    let paragraphs = text.trimmingCharacters(in: .whitespacesAndNewlines)
                        .components(separatedBy: "\n\n").dropFirst()
                    ForEach(paragraphs.indices, id: \.self) { index in
                        let paragraph = paragraphs[index]
                        if paragraph.hasPrefix("#") {
                            Text(String(paragraph.drop(while: { $0 == "#" || $0 == " " })))
                                .font(.headline).accessibilityAddTraits(.isHeader)
                        } else {
                            paragraphView(paragraph)
                        }
                    }
                } else {
                    Text("Не удалось открыть документ в приложении.")
                }
                if let url = page.publicURL {
                    Link("Открыть в браузере", destination: url)
                } else {
                    Text("Адрес публичного сайта пока не настроен.")
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding()
        }
        .id(page)
        .navigationTitle(page.title)
        .navigationBarTitleDisplayMode(.inline)
    }
}

struct FieldHome: View {
    @State private var tab = 0
    @State private var choosing = false
    @State private var request: ArchiveRequest?
    @State private var file: FieldFile?
    @State private var error: String?
    @State private var path: [FieldRecordKey] = []

    var body: some View {
        TabView(selection: $tab) {
            NavigationStack(path: $path) {
                Group {
                    if let file {
                        ArchiveList(document: file.document, demo: request?.demo == true)
                    } else if request != nil && error == nil {
                        ProgressView("Проверка полевого архива…")
                    } else {
                        List {
                            Section {
                                Button("Открыть из Файлов", systemImage: "folder") { choosing = true }
                                Button("Открыть учебный выезд", systemImage: "waveform.path.ecg") {
                                    if let url = Bundle.main.url(forResource: "field-archive-v1", withExtension: "orifield") {
                                        open(url, demo: true)
                                    }
                                }.accessibilityIdentifier("open-demo")
                            } header: {
                                Text("Быстрый старт")
                            } footer: {
                                Text("Выберите файл .orifield или изучите пример без сети. В учебном выезде откройте заметку, затем исходный свип и его значения.")
                            }
                            Section("Для работы с узлом") {
                                Button("Подключиться к узлу", systemImage: "network") { tab = 1 }
                                    .accessibilityIdentifier("start-node")
                                Text("Смотрите сохранённые измерения с Mac или Raspberry Pi в режиме чтения.")
                                    .font(.footnote).foregroundStyle(.secondary)
                            }
                            Section("О приложении") {
                                NavigationLink(FieldInformation.privacy.title) {
                                    FieldInformationView(page: .privacy)
                                }.accessibilityIdentifier("privacy-policy")
                                NavigationLink(FieldInformation.support.title) {
                                    FieldInformationView(page: .support)
                                }.accessibilityIdentifier("field-support")
                            }
                            if let error { Text(error).foregroundStyle(.red) }
                        }
                    }
                }
                .navigationTitle("Полевой архив")
                .toolbar {
                    if request != nil {
                        ToolbarItem(placement: .topBarTrailing) {
                            Button("Закрыть") { request = nil; path = []; file = nil; error = nil }
                        }
                    }
                }
                .navigationDestination(for: FieldRecordKey.self) { key in
                    if let file { ArchiveRecord(file: file, key: key) }
                }
            }
            .tabItem { Label("Архив", systemImage: "archivebox") }.tag(0)

            NodeView(isVisible: tab == 1)
                .tabItem { Label("Узел", systemImage: "network") }.tag(1)
        }
        .fileImporter(isPresented: $choosing, allowedContentTypes: [.oriField]) { result in
            do { open(try result.get(), demo: false) }
            catch { if (error as NSError).code != NSUserCancelledError { self.error = error.localizedDescription } }
        }
        .onOpenURL { open($0, demo: false) }
        .task(id: request?.id) {
            guard let requested = request else { return }
            do {
                let verified = try await FieldFile.open(requested.url)
                try Task.checkCancellation()
                guard request?.id == requested.id else { return }
                file = verified
            } catch {
                if !Task.isCancelled, request?.id == requested.id { self.error = error.localizedDescription }
            }
        }
    }

    private func open(_ url: URL, demo: Bool) {
        tab = 0
        path = []
        file = nil
        error = nil
        request = ArchiveRequest(url: url, demo: demo)
    }
}
