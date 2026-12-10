import Foundation
import SwiftUI
import AppKit
import UniformTypeIdentifiers
import SpektrKomandy

@MainActor
final class SweepContextModel: ObservableObject {
    struct Scope: Equatable {
        let server: String; let session: String; let stream: String
        static func == (a: Self, b: Self) -> Bool {
            PlatformSweepContext.sameID(a.server, b.server) && PlatformSweepContext.sameID(a.session, b.session)
                && PlatformSweepContext.sameID(a.stream, b.stream)
        }
    }
    @Published var thresholdText = "-80" { didSet { if thresholdText != oldValue { clear() } } }
    @Published var durationsText = "0.1, 0.5, 1, 5" { didSet { if durationsText != oldValue { clear() } } }
    @Published var journalFromText = "" { didSet { if journalFromText != oldValue { clear() } } }
    @Published var journalUntilText = "" { didSet { if journalUntilText != oldValue { clear() } } }
    @Published var journalGapText = "" { didSet { if journalGapText != oldValue { clear() } } }
    @Published var dossierFrequencyText = "" { didSet { if dossierFrequencyText != oldValue { clear() } } }
    @Published var baselineFromText = "" { didSet { if baselineFromText != oldValue { clear() } } }
    @Published var baselineUntilText = "" { didSet { if baselineUntilText != oldValue { clear() } } }
    @Published var baselineIncreaseText = "6" { didSet { if baselineIncreaseText != oldValue { clear() } } }
    @Published private(set) var occupancyResult: PlatformSweepOccupancy?
    @Published private(set) var interceptResult: PlatformSweepIntercept?
    @Published private(set) var conclusionResult: PlatformObservationConclusion?
    @Published private(set) var journalResult: PlatformSessionJournal?
    @Published private(set) var periodResult: PlatformPeriodConclusion?
    @Published private(set) var dossierResult: PlatformCandidateDossier?
    @Published private(set) var baselineResult: PlatformArchiveBaseline?
    @Published private(set) var exporting = false
    private var exportID: UUID?
    @Published var beforeText = "2" { didSet { if beforeText != oldValue { clear() } } }
    @Published var afterText = "2" { didSet { if afterText != oldValue { clear() } } }
    @Published private(set) var choices: [PlatformSweep] = []
    @Published private(set) var anchor: PlatformSweep?
    @Published private(set) var frozenAnchor: PlatformSweep?
    @Published private(set) var result: PlatformSweepContext?
    @Published private(set) var selectedOffset = 0
    @Published private(set) var pending = false
    @Published private(set) var errorText: String?
    private var scope: Scope?
    private var client: PlatformClient?
    private var previousValidChoices: [PlatformSweep] = []
    private var request: Task<Void, Never>?
    private var timeout: Task<Void, Never>?
    private var revision = 0
    private let timeoutNanoseconds: UInt64
    private let fetch: (PlatformClient, String, String, Int, Int) async throws -> PlatformSweepContext

    private let fetchOccupancy: (PlatformClient, String, String, Int, Int, Double) async throws -> PlatformSweepOccupancy
    private let fetchIntercept: (PlatformClient, String, String, Int, Int, [Double]) async throws -> PlatformSweepIntercept
    private let fetchConclusion: (PlatformClient, String, String, Int, Int, [Double], Double?) async throws -> PlatformObservationConclusion
    private let fetchJournal: (PlatformClient, String, String?, String?, String?, Double?) async throws -> PlatformSessionJournal
    private let fetchPeriod: (PlatformClient, String, Double, [Double], String?, String?, String?) async throws -> PlatformPeriodConclusion
    private let fetchDossier: (PlatformClient, String, Int64, Double, String?, String?, String?, Double?) async throws -> PlatformCandidateDossier
    private let fetchBaseline: (PlatformClient, String, Double, String?, String?, String?, String?, String?) async throws -> PlatformArchiveBaseline

    init(timeoutNanoseconds: UInt64 = 6_000_000_000,
         fetch: @escaping (PlatformClient, String, String, Int, Int) async throws -> PlatformSweepContext = {
             try await $0.sweepContext(sessionID: $1, sweepID: $2, before: $3, after: $4)
         },
         fetchOccupancy: @escaping (PlatformClient, String, String, Int, Int, Double) async throws -> PlatformSweepOccupancy = {
             try await $0.sweepOccupancy(sessionID: $1, sweepID: $2, before: $3, after: $4, thresholdDbm: $5)
         },
         fetchIntercept: @escaping (PlatformClient, String, String, Int, Int, [Double]) async throws -> PlatformSweepIntercept = {
             try await $0.sweepIntercept(sessionID: $1, sweepID: $2, before: $3, after: $4, durationsSeconds: $5)
         },
         fetchConclusion: @escaping (PlatformClient, String, String, Int, Int, [Double], Double?) async throws -> PlatformObservationConclusion = {
             try await $0.observationConclusion(sessionID: $1, sweepID: $2, before: $3, after: $4, durationsSeconds: $5, thresholdDbm: $6)
         },
         fetchJournal: @escaping (PlatformClient, String, String?, String?, String?, Double?) async throws -> PlatformSessionJournal = {
             try await $0.sessionJournal(sessionID: $1, streamID: $2, from: $3, until: $4, maxGapSeconds: $5)
         },
         fetchPeriod: @escaping (PlatformClient, String, Double, [Double], String?, String?, String?) async throws -> PlatformPeriodConclusion = {
             try await $0.periodConclusion(sessionID: $1, thresholdDbm: $2, durationsSeconds: $3, streamID: $4, from: $5, until: $6)
         },
         fetchDossier: @escaping (PlatformClient, String, Int64, Double, String?, String?, String?, Double?) async throws -> PlatformCandidateDossier = {
             try await $0.candidateDossier(sessionID: $1, frequencyHz: $2, thresholdDbm: $3, streamID: $4, from: $5, until: $6, maxGapSeconds: $7)
         },
         fetchBaseline: @escaping (PlatformClient, String, Double, String?, String?, String?, String?, String?) async throws -> PlatformArchiveBaseline = {
             try await $0.archiveBaseline(sessionID: $1, increaseDb: $2, streamID: $3, baselineFrom: $4, baselineUntil: $5, from: $6, until: $7)
         }) {
        self.timeoutNanoseconds = timeoutNanoseconds; self.fetch = fetch; self.fetchOccupancy = fetchOccupancy; self.fetchIntercept = fetchIntercept; self.fetchConclusion = fetchConclusion; self.fetchJournal = fetchJournal; self.fetchPeriod = fetchPeriod; self.fetchDossier = fetchDossier; self.fetchBaseline = fetchBaseline
    }

    private func count(_ text: String) -> Int? {
        let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty, text.utf8.allSatisfy({ (48...57).contains($0) }),
              let value = Int(text), PlatformContextCounts.valid(value) else { return nil }
        return value
    }
    var before: Int? { count(beforeText) }
    var after: Int? { count(afterText) }
    var canLoad: Bool { client != nil && scope != nil && anchor != nil }
    var canLoadJournal: Bool { client != nil && scope != nil }
    var selectedItem: PlatformContextItem? { result?.items.first(where: { $0.offset == selectedOffset }) }

    func configure(client: PlatformClient?, scope: Scope?, sweeps: [PlatformSweep]) {
        if self.scope != scope || self.client !== client { clear(); anchor = nil; choices = []; previousValidChoices = [] }
        self.client = client; self.scope = scope
        let retained = previousValidChoices
        var seen = Set<PlatformExactID>()
        let filtered = sweeps.filter { sweep in
            guard PlatformSweepContext.sameID(sweep.sessionId, scope?.session),
                  PlatformSweepContext.sameID(sweep.streamId, scope?.stream) else { return false }
            let valid = retained.contains(where: { NativeSpectrumTimeCache.sameSharedSweep($0, sweep) })
                || PlatformSweepContext.validSource(sweep)
            return valid && seen.insert(sweep.exactID).inserted
        }.sorted(by: PlatformSweepContext.sourcePrecedes)
        previousValidChoices = filtered
        choices = filtered
        // Polling changes only the menu. It cannot replace a full-value selection or frozen result.
        if anchor == nil { anchor = choices.last }
    }
    func selectAnchor(id: String) {
        guard let value = choices.first(where: { PlatformSweepContext.sameID($0.id, id) }) else { return }
        clear(); anchor = value
    }
    func selectRow(offset: Int) {
        guard result?.items.contains(where: { $0.offset == offset }) == true else { return }
        selectedOffset = offset
    }
    func reset() { configure(client: nil, scope: nil, sweeps: []) }
    func clear() {
        revision += 1; request?.cancel(); timeout?.cancel(); request = nil; timeout = nil
        pending = false; result = nil; occupancyResult = nil; interceptResult = nil; conclusionResult = nil; journalResult = nil; periodResult = nil; dossierResult = nil; baselineResult = nil; frozenAnchor = nil; selectedOffset = 0; errorText = nil
    }
    private func parsedDurations() -> [Double]? {
        let raw = durationsText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty else { return nil }
        let parts = raw.split(separator: ",", omittingEmptySubsequences: false).map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        guard (1...16).contains(parts.count) else { return nil }
        var values: [Double] = []
        for part in parts {
            guard !part.isEmpty, part.range(of: #"^[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$"#, options: .regularExpression) != nil,
                  let value = Double(part) else { return nil }
            values.append(value)
        }
        return PlatformSweepIntercept.validatedDurations(values)
    }
    func loadIntercept() {
        load(withOccupancy: false, withIntercept: true)
    }
    func loadConclusion() {
        load(withOccupancy: false, withIntercept: false, withConclusion: true)
    }
    func load(withOccupancy: Bool = false, withIntercept: Bool = false, withConclusion: Bool = false) {
        guard !pending, let client, let scope, let anchor else { return }
        clear()
        guard let before, let after else { errorText = "Введите целые N1 и N2 от 0 до 16."; return }
        guard PlatformSweepContext.validSource(anchor) else { errorText = "Нужен архивный dBm свип с известными настройками и корректным UTC."; return }
        let trimmedThreshold = thresholdText.trimmingCharacters(in: .whitespacesAndNewlines)
        let threshold = Double(trimmedThreshold)
        guard !withOccupancy || threshold?.isFinite == true else { errorText = "Введите конечный порог dBm."; return }
        guard !withConclusion || trimmedThreshold.isEmpty || threshold?.isFinite == true else { errorText = "Введите конечный порог dBm или оставьте поле пустым."; return }
        let conclusionThreshold: Double? = trimmedThreshold.isEmpty ? nil : threshold
        let durations = (withIntercept || withConclusion) ? parsedDurations() : nil
        guard !(withIntercept || withConclusion) || durations != nil else { errorText = "Введите 1…16 различных длительностей передачи (0, 86400] с через запятую."; return }
        let token = revision; pending = true; frozenAnchor = anchor
        request = Task { [weak self, fetch, fetchOccupancy, fetchIntercept, fetchConclusion] in
            do {
                let analysis: PlatformSweepOccupancy?
                let interceptAnalysis: PlatformSweepIntercept?
                let conclusionAnalysis: PlatformObservationConclusion?
                let value: PlatformSweepContext
                if withOccupancy, let threshold {
                    let loaded = try await fetchOccupancy(client, scope.session, anchor.id, before, after, threshold)
                    guard loaded.occupancy.thresholdDbm == threshold else { throw PlatformError.invalidResponse("Другой порог занятости") }
                    analysis = loaded; interceptAnalysis = nil; conclusionAnalysis = nil; value = loaded.context
                } else if withIntercept, let durations {
                    let loaded = try await fetchIntercept(client, scope.session, anchor.id, before, after, durations)
                    guard loaded.durationsSeconds == durations else { throw PlatformError.invalidResponse("Другие длительности перехвата") }
                    analysis = nil; interceptAnalysis = loaded; conclusionAnalysis = nil; value = loaded.context
                } else if withConclusion, let durations {
                    let loaded = try await fetchConclusion(client, scope.session, anchor.id, before, after, durations, conclusionThreshold)
                    guard loaded.window.durationsSeconds == durations, loaded.thresholdDbm == conclusionThreshold else {
                        throw PlatformError.invalidResponse("Другие параметры заключения")
                    }
                    analysis = nil; interceptAnalysis = nil; conclusionAnalysis = loaded; value = loaded.window.context
                } else {
                    analysis = nil; interceptAnalysis = nil; conclusionAnalysis = nil
                    value = try await fetch(client, scope.session, anchor.id, before, after)
                }
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                try value.validate(anchor: anchor, before: before, after: after)
                self.occupancyResult = analysis; self.interceptResult = interceptAnalysis; self.conclusionResult = conclusionAnalysis; self.result = value; self.selectedOffset = 0; self.finish()
            } catch {
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                switch error {
                case PlatformError.http(status: 404, code: _, message: _):
                    self.errorText = "Сеанс или свип не найден; старый сервер может не поддерживать архивное окно (404)."
                case PlatformError.http(status: 409, code: _, message: let message):
                    self.errorText = "Окно несовместимо по сетке, единицам, настройкам или числу точек (409): \(message)"
                case PlatformError.http(status: 413, code: _, message: _):
                    self.errorText = "Запрос превышает предел HTTP-тела сервера (413)."
                default: self.errorText = describeSession(error)
                }
                self.finish()
            }
        }
        timeout = Task { [weak self, timeoutNanoseconds] in
            do { try await Task.sleep(nanoseconds: timeoutNanoseconds) } catch { return }
            guard let self, self.matches(scope, client, token), self.pending else { return }
            self.clear(); self.errorText = "Время ожидания архивного окна истекло. Можно повторить запрос."
        }
    }
    func loadJournal() {
        guard !pending, let client, let scope else { return }
        clear()
        let rawFrom = journalFromText.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawUntil = journalUntilText.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawGap = journalGapText.trimmingCharacters(in: .whitespacesAndNewlines)
        var gapSeconds: Double?
        if !rawGap.isEmpty {
            guard rawGap.range(of: #"^[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$"#, options: .regularExpression) != nil,
                  let parsed = Double(rawGap), parsed.isFinite, parsed >= 1e-6 else {
                errorText = "Введите положительный порог разрыва >= 0.000001 с или оставьте поле пустым."
                return
            }
            gapSeconds = parsed
        }
        let fromArg = rawFrom.isEmpty ? nil : rawFrom
        let untilArg = rawUntil.isEmpty ? nil : rawUntil
        let token = revision; pending = true
        request = Task { [weak self, fetchJournal] in
            do {
                let loaded = try await fetchJournal(client, scope.session, scope.stream, fromArg, untilArg, gapSeconds)
                guard PlatformSweepContext.sameID(loaded.source.sessionId, scope.session),
                      PlatformSweepContext.sameID(loaded.source.streamId, scope.stream),
                      loaded.maxGapSeconds == gapSeconds else {
                    throw PlatformError.invalidResponse("Другие параметры журнала сеанса")
                }
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                self.journalResult = loaded; self.finish()
            } catch {
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                switch error {
                case PlatformError.http(status: 404, code: _, message: _):
                    self.errorText = "Сеанс не найден либо сервер не поддерживает журнал сеанса (404)."
                case PlatformError.http(status: 413, code: _, message: _):
                    self.errorText = "Запрос превышает предел HTTP-тела сервера (413)."
                default:
                    self.errorText = describeSession(error)
                }
                self.finish()
            }
        }
        timeout = Task { [weak self, timeoutNanoseconds] in
            do { try await Task.sleep(nanoseconds: timeoutNanoseconds) } catch { return }
            guard let self, self.matches(scope, client, token), self.pending else { return }
            self.clear(); self.errorText = "Время ожидания журнала сеанса истекло. Можно повторить запрос."
        }
    }
    func loadPeriod() {
        guard !pending, let client, let scope else { return }
        clear()
        let rawThr = thresholdText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !rawThr.isEmpty, let thr = Double(rawThr), thr.isFinite else {
            errorText = "Для заключения за период введите конечный порог dBm."
            return
        }
        guard let durations = parsedDurations() else {
            errorText = "Введите от 1 до 16 различных длительностей (0…86400 с) через запятую."
            return
        }
        let rawFrom = journalFromText.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawUntil = journalUntilText.trimmingCharacters(in: .whitespacesAndNewlines)
        let fromArg = rawFrom.isEmpty ? nil : rawFrom
        let untilArg = rawUntil.isEmpty ? nil : rawUntil
        let token = revision; pending = true
        request = Task { [weak self, fetchPeriod] in
            do {
                let loaded = try await fetchPeriod(client, scope.session, thr, durations, scope.stream, fromArg, untilArg)
                guard PlatformSweepContext.sameID(loaded.source.sessionId, scope.session),
                      PlatformSweepContext.sameID(loaded.source.streamId, scope.stream),
                      loaded.thresholdDbm == thr,
                      loaded.durationsSeconds == durations else {
                    throw PlatformError.invalidResponse("Другие параметры заключения за период")
                }
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                self.periodResult = loaded; self.finish()
            } catch {
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                switch error {
                case PlatformError.http(status: 404, code: _, message: _):
                    self.errorText = "Сеанс не найден либо сервер не поддерживает заключение за период (404)."
                case PlatformError.http(status: 413, code: _, message: _):
                    self.errorText = "Запрос превышает предел HTTP-тела сервера (413)."
                default:
                    self.errorText = describeSession(error)
                }
                self.finish()
            }
        }
        timeout = Task { [weak self, timeoutNanoseconds] in
            do { try await Task.sleep(nanoseconds: timeoutNanoseconds) } catch { return }
            guard let self, self.matches(scope, client, token), self.pending else { return }
            self.clear(); self.errorText = "Время ожидания заключения за период истекло. Можно повторить запрос."
        }
    }
    func loadDossier() {
        guard !pending, let client, let scope else { return }
        clear()
        let rawFreq = dossierFrequencyText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !rawFreq.isEmpty, rawFreq.utf8.allSatisfy({ (48...57).contains($0) }),
              let freq = Int64(rawFreq), (0...9_007_199_254_740_991).contains(freq) else {
            errorText = "Введите целую частоту кандидата в Гц (0…9007199254740991)."
            return
        }
        let rawThr = thresholdText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !rawThr.isEmpty, let thr = Double(rawThr), thr.isFinite else {
            errorText = "Для карточки кандидата введите конечный порог dBm."
            return
        }
        let rawGap = journalGapText.trimmingCharacters(in: .whitespacesAndNewlines)
        var gapSeconds: Double?
        if !rawGap.isEmpty {
            guard rawGap.range(of: #"^[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$"#, options: .regularExpression) != nil,
                  let parsed = Double(rawGap), parsed.isFinite, parsed >= 1e-6 else {
                errorText = "Введите положительный порог разрыва >= 0.000001 с или оставьте поле пустым."
                return
            }
            gapSeconds = parsed
        }
        let rawFrom = journalFromText.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawUntil = journalUntilText.trimmingCharacters(in: .whitespacesAndNewlines)
        let fromArg = rawFrom.isEmpty ? nil : rawFrom
        let untilArg = rawUntil.isEmpty ? nil : rawUntil
        let token = revision; pending = true
        request = Task { [weak self, fetchDossier] in
            do {
                let loaded = try await fetchDossier(client, scope.session, freq, thr, scope.stream, fromArg, untilArg, gapSeconds)
                guard PlatformSweepContext.sameID(loaded.source.sessionId, scope.session),
                      PlatformSweepContext.sameID(loaded.source.streamId, scope.stream),
                      loaded.frequencyHz == freq,
                      loaded.thresholdDbm == thr,
                      loaded.maxGapSeconds == gapSeconds else {
                    throw PlatformError.invalidResponse("Другие параметры карточки кандидата")
                }
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                self.dossierResult = loaded; self.finish()
            } catch {
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                switch error {
                case PlatformError.http(status: 404, code: _, message: _):
                    self.errorText = "Сеанс не найден либо сервер не поддерживает карточку кандидата (404)."
                case PlatformError.http(status: 413, code: _, message: _):
                    self.errorText = "Запрос превышает предел HTTP-тела сервера (413)."
                default:
                    self.errorText = describeSession(error)
                }
                self.finish()
            }
        }
        timeout = Task { [weak self, timeoutNanoseconds] in
            do { try await Task.sleep(nanoseconds: timeoutNanoseconds) } catch { return }
            guard let self, self.matches(scope, client, token), self.pending else { return }
            self.clear(); self.errorText = "Время ожидания карточки кандидата истекло. Можно повторить запрос."
        }
    }
    func loadBaseline() {
        guard !pending, let client, let scope else { return }
        clear()
        let rawInc = baselineIncreaseText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !rawInc.isEmpty,
              rawInc.range(of: #"^[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$"#, options: .regularExpression) != nil,
              let parsedInc = Double(rawInc), parsedInc.isFinite, (0.0...120.0).contains(parsedInc) else {
            errorText = "Введите прирост к эталону от 0 до 120 dB."
            return
        }
        let inc = parsedInc == 0.0 ? 0.0 : parsedInc
        let rawBaseFrom = baselineFromText.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawBaseUntil = baselineUntilText.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawFrom = journalFromText.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawUntil = journalUntilText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !rawBaseUntil.isEmpty || !rawFrom.isEmpty else {
            errorText = "Задайте конец эталона (Эталон по UTC) или начало наблюдения (Журнал с UTC)."
            return
        }
        let bFromArg = rawBaseFrom.isEmpty ? nil : rawBaseFrom
        let bUntilArg = rawBaseUntil.isEmpty ? nil : rawBaseUntil
        let fromArg = rawFrom.isEmpty ? nil : rawFrom
        let untilArg = rawUntil.isEmpty ? nil : rawUntil
        let token = revision; pending = true
        request = Task { [weak self, fetchBaseline] in
            do {
                let loaded = try await fetchBaseline(client, scope.session, inc, scope.stream, bFromArg, bUntilArg, fromArg, untilArg)
                guard PlatformSweepContext.sameID(loaded.source.sessionId, scope.session),
                      PlatformSweepContext.sameID(loaded.source.streamId, scope.stream),
                      loaded.increaseDb == inc else {
                    throw PlatformError.invalidResponse("Другие параметры отличий от эталона")
                }
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                self.baselineResult = loaded; self.finish()
            } catch {
                guard let self, !Task.isCancelled, self.matches(scope, client, token) else { return }
                switch error {
                case PlatformError.http(status: 404, code: _, message: _):
                    self.errorText = "Сеанс не найден либо сервер не поддерживает отличия от эталона (404)."
                case PlatformError.http(status: 413, code: _, message: _):
                    self.errorText = "Запрос превышает предел HTTP-тела сервера (413)."
                default:
                    self.errorText = describeSession(error)
                }
                self.finish()
            }
        }
        timeout = Task { [weak self, timeoutNanoseconds] in
            do { try await Task.sleep(nanoseconds: timeoutNanoseconds) } catch { return }
            guard let self, self.matches(scope, client, token), self.pending else { return }
            self.clear(); self.errorText = "Время ожидания отличий от эталона истекло. Можно повторить запрос."
        }
    }
    var canExport: Bool { (occupancyResult != nil || interceptResult != nil || conclusionResult != nil || journalResult != nil || periodResult != nil || dossierResult != nil || baselineResult != nil) && !pending && !exporting }
    struct ExportTicket { let id: UUID; let revision: Int; let bytes: Data; let filename: String }
    func beginExport() -> ExportTicket? {
        guard !exporting, !pending else { return nil }
        do {
            let bytes: Data
            let filename: String
            if let baselineResult {
                bytes = try baselineResult.exportData()
                filename = "archive-baseline.json"
            } else if let dossierResult {
                bytes = try dossierResult.exportData()
                filename = "candidate-dossier.json"
            } else if let periodResult {
                bytes = try periodResult.exportData()
                filename = "period-conclusion.json"
            } else if let journalResult {
                bytes = try journalResult.exportData()
                filename = "session-journal.json"
            } else if let conclusionResult {
                bytes = try conclusionResult.exportData()
                filename = "observation-conclusion.json"
            } else if let interceptResult {
                bytes = try interceptResult.exportData()
                filename = "sweep-intercept.json"
            } else if let occupancyResult {
                bytes = try occupancyResult.exportData()
                filename = "sweep-occupancy.json"
            } else {
                return nil
            }
            let id = UUID(); exportID = id; exporting = true
            return ExportTicket(id: id, revision: revision, bytes: bytes, filename: filename)
        } catch { errorText = describeSession(error); return nil }
    }
    func finishExport(_ ticket: ExportTicket, to url: URL?) {
        guard exportID == ticket.id else { return }
        defer { exportID = nil; exporting = false }
        guard let url, url.isFileURL, ticket.revision == revision, !pending, (occupancyResult != nil || interceptResult != nil || conclusionResult != nil || journalResult != nil || periodResult != nil || dossierResult != nil || baselineResult != nil) else { return }
        do { try ticket.bytes.write(to: url, options: .atomic) }
        catch { errorText = describeSession(error) }
    }
    private func matches(_ scope: Scope, _ client: PlatformClient, _ token: Int) -> Bool {
        self.scope == scope && self.client === client && revision == token
    }
    private func finish() { timeout?.cancel(); timeout = nil; request = nil; pending = false }
}

struct RemoteSweepContextPane: View {
    @ObservedObject var model: SweepContextModel
    var body: some View {
        GroupBox("Архивное окно N1/N2 · исходные dBm") {
            VStack(alignment: .leading, spacing: 8) {
                Menu("Выбрать опорный свип из полученных (\(model.choices.count))") {
                    ForEach(model.choices.indices, id: \.self) { index in
                        let sweep = model.choices[index]
                        Button("\(sweep.id) · \(sweep.interval.startedAt)") { model.selectAnchor(id: sweep.id) }
                    }
                }.disabled(model.choices.isEmpty)
                Text("Опорный свип: \(model.anchor?.id ?? "нет подходящего свипа")").fixedSize(horizontal: false, vertical: true)
                HStack {
                    input("N1 · до", text: $model.beforeText)
                    input("N2 · после", text: $model.afterText)
                    input("Порог, dBm", text: $model.thresholdText, placeholder: "-80")
                    HStack {
                        Text("Длительности, с")
                        TextField("0.1, 0.5, 1, 5", text: $model.durationsText)
                            .textFieldStyle(.roundedBorder).frame(width: 120).accessibilityLabel("Длительности, с")
                    }
                }
                HStack {
                    HStack {
                        Text("Журнал с UTC")
                        TextField("необяз.", text: $model.journalFromText)
                            .textFieldStyle(.roundedBorder).frame(width: 145).accessibilityLabel("Журнал с UTC")
                    }
                    HStack {
                        Text("по UTC")
                        TextField("необяз.", text: $model.journalUntilText)
                            .textFieldStyle(.roundedBorder).frame(width: 145).accessibilityLabel("Журнал по UTC")
                    }
                    input("Разрыв, с", text: $model.journalGapText, placeholder: "3×мед")
                    HStack {
                        Text("Частота, Гц")
                        TextField("100000000", text: $model.dossierFrequencyText)
                            .textFieldStyle(.roundedBorder).frame(width: 100).accessibilityLabel("Частота кандидата, Гц")
                    }
                }
                HStack {
                    HStack {
                        Text("Эталон с UTC")
                        TextField("необяз.", text: $model.baselineFromText)
                            .textFieldStyle(.roundedBorder).frame(width: 145).accessibilityLabel("Эталон с UTC")
                    }
                    HStack {
                        Text("Эталон по UTC")
                        TextField("конец эталона", text: $model.baselineUntilText)
                            .textFieldStyle(.roundedBorder).frame(width: 145).accessibilityLabel("Эталон по UTC")
                    }
                    input("Прирост, dB", text: $model.baselineIncreaseText, placeholder: "0…120")
                }
                Text("N1 = 2 и N2 = 2 — начальные примеры. Допустимо 0…16 с каждой стороны. Для соседей после опорного выберите более ранний свип.").foregroundStyle(.secondary)
                HStack {
                    Button("Загрузить окно") { model.load() }.disabled(!model.canLoad || model.pending)
                    Button("Занятость") { model.load(withOccupancy: true) }.disabled(!model.canLoad || model.pending)
                    Button("Границы перехвата") { model.loadIntercept() }.disabled(!model.canLoad || model.pending)
                    Button("Заключение по окну") { model.loadConclusion() }.disabled(!model.canLoad || model.pending)
                    Button("Журнал сеанса") { model.loadJournal() }.disabled(!model.canLoadJournal || model.pending)
                    Button("Заключение за период") { model.loadPeriod() }.disabled(!model.canLoadJournal || model.pending)
                    Button("Карточка кандидата") { model.loadDossier() }.disabled(!model.canLoadJournal || model.pending)
                    Button("Отличия от эталона") { model.loadBaseline() }.disabled(!model.canLoadJournal || model.pending)
                    Button("Экспорт JSON…") { exportFile() }.disabled(!model.canExport)
                    Button(model.pending ? "Отмена и очистка" : "Очистить окно") { model.clear() }
                    if model.pending { ProgressView().controlSize(.small) }
                }
                if let analysis = model.occupancyResult { occupancyView(analysis) }
                if let intercept = model.interceptResult { interceptView(intercept) }
                if let conclusion = model.conclusionResult { conclusionView(conclusion) }
                if let journal = model.journalResult { journalView(journal) }
                if let period = model.periodResult { periodView(period) }
                if let dossier = model.dossierResult { dossierView(dossier) }
                if let baseline = model.baselineResult { baselineView(baseline) }
                if let result = model.result { resultView(result) }
                ErrorLine(text: model.errorText)
                Text("Только чтение архива по кнопке. Ближайшие свипы того же сеанса и потока упорядочены по UTC начала, затем точному ID. Опрос обновляет только варианты выбора. Выбранный свип и результат не меняются. Это основа N1/N2, не автоматический захват, не настройка ControlTask и не связь с кандидатом.")
                    .foregroundStyle(.secondary)
            }.font(.caption).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
        }.onDisappear { model.clear() }
    }
    private func exportFile() {
        guard let ticket = model.beginExport() else { return }
        let panel = NSSavePanel()
        panel.allowedContentTypes = [.json]; panel.nameFieldStringValue = ticket.filename
        panel.begin { response in model.finishExport(ticket, to: response == .OK ? panel.url : nil) }
    }
    private func baselineView(_ analysis: PlatformArchiveBaseline) -> some View {
        let diff = analysis.difference
        let cond = diff.conditions
        let reg = diff.registered
        return VStack(alignment: .leading, spacing: 4) {
            Text("Отличия от эталона по архиву сеанса (не является заключением об отсутствии устройств)").fontWeight(.semibold)
            Text("Сеанс: \(cond.sessionId) · поток: \(cond.streamId) · эталон: \(cond.baseline.startedAt) … \(cond.baseline.endedAt) (\(cond.baseline.sweeps) свипов) · наблюдение: \(cond.startedAt) … \(cond.endedAt) (\(cond.sweeps) свипов)")
            if reg.runsCompared == 0 {
                Text("Ни один участок наблюдения не сравнивался с эталоном: их сетки в эталоне нет.")
            } else if reg.exceedingSamples == 0 {
                Text("По приросту >= \(reg.increaseDb) dB отличий не зарегистрировано (\(reg.samples) отсчётов). Это не означает отсутствия устройств.")
            } else if let peak = diff.peak {
                Text("По приросту >= \(reg.increaseDb) dB: отличий \(reg.exceedingSamples) из \(reg.samples) отсчётов (сравнено уч.: \(reg.runsCompared)/\(diff.runs.count)) · пик прироста \(peak.increaseDb) dB на \(peak.frequencyHz) Гц (\(peak.levelDbm) dBm против эталона \(peak.baselineDbm) dBm, \(peak.sweepId), уч. \(peak.run))")
            }
            Text("SHA-256 эталона: \(analysis.source.baselineSha256) · SHA-256 наблюдения: \(analysis.source.recordSha256)").monospacedDigit().foregroundStyle(.secondary)
            DisclosureGroup("Что этим не доказано (\(diff.notEstablished.count))") {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(diff.notEstablished.indices, id: \.self) { index in
                        Text("• \(diff.notEstablished[index].text)").foregroundStyle(.secondary)
                    }
                }
            }
        }
    }
    private func dossierView(_ analysis: PlatformCandidateDossier) -> some View {
        let d = analysis.dossier
        let cond = d.conditions
        let ep = d.episodes
        return VStack(alignment: .leading, spacing: 4) {
            Text("Карточка кандидата по архиву сеанса (не является опознанием источника)").fontWeight(.semibold)
            Text("Сеанс: \(cond.sessionId) · поток: \(cond.streamId) · частота: \(cond.frequencyHz) Гц · покрытие: \(cond.coveringSweeps)/\(cond.sweeps) свипов (\(cond.startedAt) … \(cond.endedAt), \(cond.durationSeconds) с)")
            if let lv = d.levels {
                Text("По порогу > \(cond.thresholdDbm) dBm: превышений \(lv.exceedingSweeps) из \(cond.coveringSweeps) свипов · эпизодов: \(ep.count) (\(ep.totalSeconds) с, \((ep.share * 100).formatted(.number.precision(.fractionLength(0...2)))) %) · уровни \(lv.min) / \(lv.median) / \(lv.max) dBm (\(lv.maxSweepId))")
            } else {
                Text("По порогу > \(cond.thresholdDbm) dBm: превышений не зарегистрировано (\(cond.coveringSweeps) отсчётов). Это не означает отсутствия устройств.")
            }
            if let sched = d.schedule {
                Text("Повторение (\(sched.intervals) инт.): \(sched.minSeconds) / \(sched.medianSeconds) / \(sched.maxSeconds) с · вне ±\(sched.tolerancePercent)% медианы: \(sched.irregular)/\(sched.intervals)")
            }
            Text("SHA-256 записи: \(analysis.source.recordSha256)").monospacedDigit().foregroundStyle(.secondary)
            DisclosureGroup("Что этим не доказано (\(d.notEstablished.count))") {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(d.notEstablished.indices, id: \.self) { index in
                        Text("• \(d.notEstablished[index].text)").foregroundStyle(.secondary)
                    }
                }
            }
        }
    }
    private func periodView(_ analysis: PlatformPeriodConclusion) -> some View {
        let c = analysis.conclusion
        let cond = c.conditions
        let reg = c.registered
        let bw = c.betweenSweeps
        return VStack(alignment: .leading, spacing: 4) {
            Text("Заключение за период по архиву сеанса (не является заключением об отсутствии устройств)").fontWeight(.semibold)
            Text("Сеанс: \(cond.sessionId) · поток: \(cond.streamId) · запись: \(cond.startedAt) … \(cond.endedAt) (\(cond.durationSeconds) с, \(cond.sweeps) свипов в \(cond.runs) уч.)")
            Text("По порогу > \(reg.thresholdDbm) dBm: \(reg.exceedingSamples) из \(reg.samples) отсчётов (участков с превышением: \(reg.runsWithExceedance)/\(c.runs.count)) · пик периода \(c.peak.level) dBm на \(c.peak.frequencyHz) Гц (\(c.peak.sweepId), уч. \(c.peak.run))")
            Text("Промежутки между свипами: переходов \(bw.count), всего \(bw.totalSeconds) с · Вероятность обнаружения: unknown")
            Text("SHA-256 записи: \(analysis.source.recordSha256)").monospacedDigit().foregroundStyle(.secondary)
            DisclosureGroup("Что этим не доказано (\(c.notEstablished.count))") {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(c.notEstablished.indices, id: \.self) { index in
                        Text("• \(c.notEstablished[index].text)").foregroundStyle(.secondary)
                    }
                }
            }
        }
    }
    private func journalView(_ analysis: PlatformSessionJournal) -> some View {
        let j = analysis.journal
        let c = j.conditions
        let b = j.breaks
        return VStack(alignment: .leading, spacing: 4) {
            Text("Журнал сеанса по архиву (описывает запись, а не эфир)").fontWeight(.semibold)
            Text("Сеанс: \(c.sessionId) · поток: \(c.streamId) · запись: \(c.startedAt) … \(c.endedAt) (\(c.durationSeconds) с, \(c.sweeps) свипов, событий за период: \(c.events))")
            if let threshold = c.breakThresholdSeconds {
                Text("Порог разрыва: > \(threshold) с (\(c.thresholdFrom == "option" ? "задан явно" : "3 медианных цикла")) · разрывов: \(b.count), всего \(b.totalSeconds) с (\((b.share * 100).formatted(.number.precision(.fractionLength(0...2)))) %)")
            } else {
                Text("В периоде один свип: промежутков между свипами нет, разрывы не оцениваются.")
            }
            Text("SHA-256 записи: \(analysis.source.recordSha256) · SHA-256 журнала: \(analysis.source.journalSha256)")
                .monospacedDigit().foregroundStyle(.secondary)
            DisclosureGroup("Что этим не доказано (\(j.notEstablished.count))") {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(j.notEstablished.indices, id: \.self) { index in
                        Text("• \(j.notEstablished[index].text)").foregroundStyle(.secondary)
                    }
                }
            }
        }
    }
    private func conclusionView(_ analysis: PlatformObservationConclusion) -> some View {
        let c = analysis.conclusion
        return VStack(alignment: .leading, spacing: 4) {
            Text("Заключение по окну наблюдения (не является заключением об отсутствии устройств)").fontWeight(.semibold)
            Text("Период: \(c.conditions.startedAt) … \(c.conditions.endedAt) (\(c.conditions.durationSeconds) с) · \(c.conditions.sweeps) свипов × \(c.conditions.points) точек · пик \(c.peak.level) \(c.conditions.levelUnit) на \(c.peak.frequencyHz) Гц (\(c.peak.sweepId))")
            if let reg = c.registered {
                Text("По порогу > \(reg.thresholdDbm) \(c.conditions.levelUnit): \(reg.exceedingSamples) из \(reg.sampleCount * reg.bins) отсчётов (\(reg.binsWithExceedance) из \(reg.bins) частот). Это не означает отсутствия устройств.")
            } else {
                Text("Порог не задан: уровни с порогом не сравнивались.")
            }
            DisclosureGroup("Что этим не доказано (\(c.notEstablished.count))") {
                VStack(alignment: .leading, spacing: 2) {
                    ForEach(c.notEstablished.indices, id: \.self) { index in
                        Text("• \(c.notEstablished[index].text)").foregroundStyle(.secondary)
                    }
                }
            }
        }
    }
    private func interceptView(_ analysis: PlatformSweepIntercept) -> some View {
        let summary = analysis.intercept
        func pct(_ v: Double?) -> String { v.map { "\(($0 * 100).formatted(.number.precision(.fractionLength(0...2)))) %" } ?? "unknown" }
        func sec(_ v: Double?) -> String { v.map { "\($0) с" } ?? "unknown" }
        return VStack(alignment: .leading, spacing: 4) {
            Text("Границы перехвата по времени свипов · циклов \(summary.cycleCount) · время циклов \(summary.cycleTimeSeconds) с · покрытие \(summary.coveredTimeSeconds) с (\(pct(summary.coveredFraction)))")
            Text("Слепое время (медиана / макс): \(sec(summary.blindSeconds.median)) / \(sec(summary.blindSeconds.max)) · наименьшая длительность совпадения (lower / sequential / upper): \(sec(summary.guaranteedSeconds.lower)) / \(sec(summary.guaranteedSeconds.sequential)) / \(sec(summary.guaranteedSeconds.upper))")
            Text("Вероятность обнаружения не оценивалась (unknown): расчёт использует только интервалы свипов, без уровня сигнала, SNR и детектора.").foregroundStyle(.secondary)
            ForEach(summary.intercept.indices, id: \.self) { index in
                let row = summary.intercept[index]
                Text("τ = \(row.seconds) с → lower \(pct(row.lower)) · sequential \(pct(row.sequential)) · upper \(pct(row.upper))")
                    .monospacedDigit()
            }
        }
    }
    private func occupancyView(_ analysis: PlatformSweepOccupancy) -> some View {
        let summary = analysis.occupancy
        return VStack(alignment: .leading, spacing: 4) {
            Text("Доля свипов с уровнем строго > \(summary.thresholdDbm) dBm · N=\(summary.sampleCount)")
            Text("Интервал \(summary.acquisitionSpanSeconds) с · покрытие сбора \(summary.acquisitionCoveredSeconds) с · пропуски \(summary.acquisitionGapSeconds) с (\(summary.acquisitionGapCount))")
            Text("Это доля отсчётов, не временная занятость эфира. Недостающие свипы не считаются тишиной.").foregroundStyle(.secondary)
            DisclosureGroup("Все \(analysis.context.points) частотных отсчётов") {
                ScrollView {
                    LazyVStack(alignment: .leading) {
                        ForEach(summary.exceedanceCounts.indices, id: \.self) { index in
                            Text("[\(index)] \(analysis.context.frequenciesHz[index]) Гц · \(summary.exceedanceCounts[index])/\(summary.sampleCount) · \((summary.sampleFractions[index] * 100).formatted()) %")
                        }
                    }
                }.frame(height: 160)
            }
        }
    }
    private func input(_ title: String, text: Binding<String>, placeholder: String = "0…16") -> some View {
        HStack { Text(title); TextField(placeholder, text: text).textFieldStyle(.roundedBorder).frame(width: 65).accessibilityLabel(title) }
    }
    private func resultView(_ result: PlatformSweepContext) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("Зафиксировано: \(result.anchorId) · сеанс \(result.sessionId) · поток \(result.streamId)")
            Text("\(result.complete ? "Полное окно" : "Неполное окно"): запрошено до/после \(result.requested.before)/\(result.requested.after), получено \(result.available.before)/\(result.available.after), недостаёт \(result.missing.before)/\(result.missing.after)")
                .fontWeight(.semibold)
            Text("\(result.items.count) свипов · \(result.points) точек в каждом · порядок started_at_then_id")
            ScrollView {
                VStack(alignment: .leading, spacing: 8) {
                    ForEach(result.items, id: \.offset) { item in
                        VStack(alignment: .leading, spacing: 3) {
                            Button("\(item.offset == 0 ? "Опорный" : "Смещение") \(item.offset > 0 ? "+" : "")\(item.offset) · \(item.id)") { model.selectRow(offset: item.offset) }
                                .fontWeight(model.selectedOffset == item.offset ? .bold : .regular)
                            Text("ID: \(item.id)").fixedSize(horizontal: false, vertical: true)
                            Text("UTC: \(item.interval.startedAt) — \(item.interval.endedAt)").fixedSize(horizontal: false, vertical: true)
                            DisclosureGroup("Полные настройки, включая sequence") { Text(contextSettingsText(item.settings)) }
                        }.frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }.frame(maxHeight: 340)
            if let item = model.selectedItem {
                Text("Выбранный исходный спектр: \(item.id) · смещение \(item.offset)")
                SweepContextChart(frequenciesHz: result.frequenciesHz, levels: item.levels)
                DisclosureGroup("Все \(result.points) исходные значения dBm") {
                    ScrollView {
                        LazyVStack(alignment: .leading) {
                            ForEach(item.levels.indices, id: \.self) { index in
                                Text("[\(index)] \(result.frequenciesHz[index]) Гц: \(String(item.levels[index])) dBm")
                            }
                        }
                    }.frame(height: 150)
                }
            }
        }
    }
}

private func contextSettingsText(_ settings: [String: PlatformComparisonSetting]) -> String {
    func text(_ value: PlatformComparisonSetting) -> String {
        switch value {
        case .string(let value): return "\"\(value)\""
        case .number(let value): return String(value)
        case .boolean(let value): return value ? "true" : "false"
        case .null: return "null"
        case .array(let values): return "[" + values.map(text).joined(separator: ", ") + "]"
        case .object(let values): return "{" + contextSettingsText(values) + "}"
        }
    }
    return settings.keys.sorted { $0.utf8.lexicographicallyPrecedes($1.utf8) }.map { "\($0): \(text(settings[$0]!))" }.joined(separator: ", ")
}

struct SweepContextChart: View {
    let frequenciesHz: [Int64]
    let levels: [Double]
    static func points(frequenciesHz: [Int64], levels: [Double]) -> [PlotPoint] {
        zip(frequenciesHz, levels).map { PlotPoint(x: Double($0), y: $1) }
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text("Исходные dBm: \(String(levels.min()!))…\(String(levels.max()!))")
            Canvas { context, size in
                let scale = TraceChartVerticalScale(minimum: levels.min()!, maximum: levels.max()!)
                func point(_ index: Int) -> CGPoint {
                    CGPoint(x: ThreeSweepThresholdsChart.x(frequenciesHz[index], first: frequenciesHz.first!, last: frequenciesHz.last!, width: size.width),
                            y: 12 + (1 - scale.fraction(levels[index])) * max(size.height - 24, 1))
                }
                var path = Path(); path.move(to: point(0))
                for index in levels.indices.dropFirst() { path.addLine(to: point(index)) }
                context.stroke(path, with: .color(.blue), lineWidth: 1.3)
                // Render every raw bin, including a single-bin or repeated-frequency grid.
                for index in levels.indices {
                    let center = point(index)
                    context.fill(Path(ellipseIn: CGRect(x: center.x - 2, y: center.y - 2, width: 4, height: 4)), with: .color(.blue))
                }
            }.frame(height: 220).background(Color.primary.opacity(0.04))
            Text("Частота, Гц: \(frequenciesHz.first!)…\(frequenciesHz.last!) · все \(levels.count) точек, включая повторяющиеся частоты")
        }
    }
}
