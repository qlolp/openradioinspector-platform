import SwiftUI
import CoreGraphics
import Observation
import SpektrKomandy

struct NativeSpectrumPlotSources: Equatable, Sendable {
    let ids: [PlatformExactID]
    let selected: PlatformExactID?
    let bounds: PlatformSpectrumScale?
    let threshold: Double?
    let reference: PlatformExactID?
}

struct NativeSpectrumPlotRequest: Equatable, Sendable {
    let sources: NativeSpectrumPlotSources
    let raster: NativeSpectrumRasterWindow?
}

/// Coalesces rapid 10 Hz sweep arrivals and 60 Hz pan/zoom updates without
/// cancelling an almost-finished off-main rasterization and discarding its rows.
@MainActor
@Observable
final class NativeSpectrumPlotCoordinator {
    struct JobInput: Sendable {
        let sources: NativeSpectrumPlotSources
        let visibleRange: ClosedRange<Double>
        let fullRange: ClosedRange<Double>
        let sweeps: [PlatformSweep]
        let selected: PlatformSweep?
        let bounds: PlatformSpectrumScale?
        let threshold: Double?
        let reference: PlatformSweep?
    }

    private(set) var prepared = NativeSpectrumRenderCache()
    private(set) var preparedRequest: NativeSpectrumPlotRequest?

    @ObservationIgnored let rowStore = NativeSpectrumRowStore()
    @ObservationIgnored private var activeTask: Task<Void, Never>?
    @ObservationIgnored private var inFlightRequest: NativeSpectrumPlotRequest?
    @ObservationIgnored private var pending: JobInput?
    @ObservationIgnored private var generation: UInt64 = 0

    func enqueue(_ input: JobInput) {
        let targetRaster = NativeSpectrumRasterWindow.covering(
            input.visibleRange,
            within: input.fullRange,
            previous: preparedRequest?.raster
        )
        let targetRequest = NativeSpectrumPlotRequest(sources: input.sources, raster: targetRaster)
        if preparedRequest == targetRequest {
            pending = nil
            return
        }
        if input.sweeps.isEmpty || input.bounds == nil {
            stop()
            prepared = (try? NativeSpectrumRenderCache.prepare(
                input.sweeps,
                selected: input.selected,
                bounds: input.bounds,
                threshold: input.threshold,
                reference: input.reference,
                viewport: targetRaster?.range,
                rasterWidth: targetRaster?.pixelWidth
            )) ?? NativeSpectrumRenderCache()
            preparedRequest = targetRequest
            return
        }
        if activeTask != nil {
            if inFlightRequest == targetRequest {
                pending = nil
            } else {
                pending = input
            }
            return
        }
        startWorker(input: input, request: targetRequest)
    }

    func stop() {
        generation &+= 1
        activeTask?.cancel()
        activeTask = nil
        inFlightRequest = nil
        pending = nil
    }

    private func startWorker(input: JobInput, request: NativeSpectrumPlotRequest) {
        let runGeneration = generation
        let previous = prepared
        let store = rowStore
        let raster = request.raster
        inFlightRequest = request
        activeTask = Task { @MainActor [weak self] in
            let detached = Task.detached(priority: .userInitiated) {
                try NativeSpectrumRenderCache.prepare(
                    input.sweeps,
                    selected: input.selected,
                    bounds: input.bounds,
                    threshold: input.threshold,
                    reference: input.reference,
                    viewport: raster?.range,
                    rasterWidth: raster?.pixelWidth,
                    previous: previous,
                    rowStore: store
                )
            }
            do {
                let result = try await withTaskCancellationHandler(
                    operation: { try await detached.value },
                    onCancel: { detached.cancel() }
                )
                guard let self, !Task.isCancelled, self.generation == runGeneration else { return }
                self.prepared = result
                self.preparedRequest = request
            } catch is CancellationError {
                guard let self, self.generation == runGeneration else { return }
            } catch {
                guard let self, self.generation == runGeneration else { return }
                NativeAcceptanceTrace.shared?.record("native.error", ["message": error.localizedDescription])
            }
            guard let self, self.generation == runGeneration else { return }
            self.activeTask = nil
            self.inFlightRequest = nil
            if let next = self.pending {
                self.pending = nil
                self.enqueue(next)
            }
        }
    }
}

struct NativeSpectrumPlot: View {
    let sweeps: [PlatformSweep]
    let selected: PlatformSweep?
    let bounds: PlatformSpectrumScale?
    let range: ClosedRange<Double>
    let threshold: Double?
    let cursor: NativeSpectrumSample?
    let markers: [NativeSpectrumSample]
    let layout: NativeSpectrumPlotLayout
    let timeline: NativeSpectrumTimeline
    var showMinimum = true
    var showMaximum = true
    var reference: PlatformSweep? = nil
    var signalChanges: [NativeSignalChange] = []
    @State private var coordinator = NativeSpectrumPlotCoordinator()

    var body: some View {
        let acceptance=NativeAcceptanceTrace.shared
        let fullLower=Double(selected?.frequenciesHz.first ?? 0)
        let fullUpper=max(fullLower+1,Double(selected?.frequenciesHz.last ?? 1))
        let fullRange=fullLower...fullUpper
        let selectedID=selected?.exactID
        let prepared=coordinator.prepared
        let preparedRequest=coordinator.preparedRequest
        let raster=NativeSpectrumRasterWindow.covering(range,within:fullRange,previous:preparedRequest?.raster)
        let sources=NativeSpectrumPlotSources(ids:sweeps.map(\.exactID),selected:selectedID,bounds:bounds,threshold:threshold,reference:reference?.exactID)
        let request=NativeSpectrumPlotRequest(sources:sources,raster:raster)
        let ready=preparedRequest==request
        let geometryReady=preparedRequest?.sources==request.sources
        // A new marker may certify only geometry prepared from that exact source.
        let evidence=ready && raster != nil ? acceptance?.frame(for:selected?.id,viewport:range):nil
        let markerTag=acceptance?.tag ?? 0
        // Only captured, immutable paths/bitmaps enter the renderer. Composite
        // them asynchronously so drawing does not hold up UI input and delivery.
        Canvas(rendersAsynchronously: true) { context, _ in
            let plot = layout.spectrum, water = layout.waterfall
            func x(_ hz: Double) -> Double { plot.minX + (hz - range.lowerBound) / (range.upperBound - range.lowerBound) * plot.width }
            func label(_ text: String, _ point: CGPoint, color: Color = .white.opacity(0.82), anchor: UnitPoint = .center) {
                context.draw(Text(text).font(.system(size: 10, design: .monospaced)).foregroundStyle(color), at: point, anchor: anchor)
            }
            func line(_ a: CGPoint, _ b: CGPoint, color: Color, dashed: Bool = false) {
                var path = Path(); path.move(to: a); path.addLine(to: b)
                context.stroke(path, with: .color(color), style: StrokeStyle(lineWidth: 1, dash: dashed ? [4, 3] : []))
            }
            context.fill(Path(plot), with: .color(.white.opacity(0.035)))
            context.fill(Path(water), with: .color(.black))
            for i in 0...4 {
                let f = Double(i) / 4
                let px = plot.minX + f * plot.width
                line(CGPoint(x: px, y: plot.minY), CGPoint(x: px, y: plot.maxY), color: .white.opacity(0.14))
                let frequency = range.lowerBound + f * (range.upperBound - range.lowerBound)
                label(String(format: "%.3f", frequency / 1_000_000), CGPoint(x: px, y: plot.maxY + 12), anchor: i == 4 ? .trailing : .center)
                if let bounds {
                    let py = plot.maxY - f * plot.height
                    line(CGPoint(x: plot.minX, y: py), CGPoint(x: plot.maxX, y: py), color: .white.opacity(0.14))
                    label(String(format: "%.1f", bounds.lower + f * (bounds.upper - bounds.lower)), CGPoint(x: plot.minX - 7, y: py), anchor: .trailing)
                }
            }
            label("дБм", CGPoint(x: 8, y: 8), anchor: .leading)
            label("МГц", CGPoint(x: 8, y: plot.maxY + 12), anchor: .leading)
            label("UTC", CGPoint(x: 8, y: water.minY - 8), anchor: .leading)
            if geometryReady, let bounds, let selected {
                func y(_ level: Double) -> Double { plot.maxY - bounds.fraction(level) * plot.height }
                var clipped = context; clipped.clip(to: Path(plot))
                let span=range.upperBound-range.lowerBound
                var transform=CGAffineTransform(a:(prepared.upper-prepared.lower)/span*plot.width,b:0,c:0,d:plot.height,
                    tx:x(prepared.lower),ty:plot.maxY)
                func trace(_ path:CGPath?, color: Color, width: Double) {
                    guard let path=path?.copy(using:&transform) else{return}
                    clipped.stroke(Path(path), with: .color(color), lineWidth: width)
                }
                // Envelopes cover exactly the displayed history, never an unrelated grid.
                if showMinimum {trace(prepared.minimum,color:.cyan.opacity(0.6),width:1)}
                if showMaximum {trace(prepared.maximum,color:.orange.opacity(0.7),width:1)}
                trace(prepared.reference,color:.purple,width:1.5)
                for sample in prepared.thresholdPoints {
                    let point=sample.applying(transform)
                    guard plot.contains(point) else{continue}
                    clipped.fill(Path(ellipseIn:CGRect(x:point.x-2,y:point.y-2,width:4,height:4)),with:.color(.red))
                }
                trace(prepared.current, color: .white, width: 1.5)
                if let threshold, threshold >= bounds.lower, threshold <= bounds.upper {
                    line(CGPoint(x: plot.minX, y: y(threshold)), CGPoint(x: plot.maxX, y: y(threshold)), color: .red, dashed: true)
                }
                let labelCount = max(1, min(3, Int(plot.width / 240)))
                var peaks:[Int]=[]
                for i in prepared.peakCandidates where range.contains(Double(selected.frequenciesHz[i])) {
                    if peaks.allSatisfy({abs($0-i)>=3}) {peaks.append(i)}
                    if peaks.count==labelCount {break}
                }
                for (number, bin) in peaks.enumerated() {
                    let point = CGPoint(x: x(Double(selected.frequenciesHz[bin])), y: y(selected.levels[bin]))
                    let caption = CGPoint(x: plot.minX + plot.width * (Double(number) + 0.5) / Double(labelCount), y: 7)
                    // Match the legend by rank without leader lines crossing the entire trace.
                    let badge = CGPoint(x: min(plot.maxX - 12, max(plot.minX + 12, point.x)),
                                        y: max(plot.minY + 9, point.y - 12))
                    label("P\(number + 1)", badge, color: .yellow)
                    context.fill(Path(ellipseIn: CGRect(x: point.x - 3, y: point.y - 3, width: 6, height: 6)), with: .color(.yellow))
                    label("P\(number + 1) \(String(format: "%.3f", Double(selected.frequenciesHz[bin]) / 1_000_000)) МГц · \(String(format: "%.1f", selected.levels[bin])) дБм", caption, color: .yellow)
                }
            }
            for row in timeline.rows {
                guard let rect = timeline.waterfallRect(for: row, in: water) else { continue }
                let rowID=row.sweep.exactID
                var band = context
                band.clip(to: Path(rect))
                if geometryReady, let raster = prepared.rowByID[rowID] {
                    let span=range.upperBound-range.lowerBound
                    let imageRect=CGRect(x:water.minX+(raster.lower-range.lowerBound)/span*water.width,y:rect.minY,
                        width:(raster.upper-raster.lower)/span*water.width,height:rect.height)
                    band.draw(Image(decorative: raster.image, scale: 1), in: imageRect)
                }
                if selectedID == rowID {
                    band.stroke(Path(rect), with: .color(.yellow.opacity(0.85)), lineWidth: 1)
                }
            }
            if !timeline.rows.isEmpty {
                for i in 0...2 {
                    let f = Double(i) / 2
                    let time = timeline.end.addingTimeInterval(-f * timeline.duration)
                    label(String(NativeSpectrumTimeline.utc(time).prefix(8)), CGPoint(x: water.minX - 7, y: water.minY + f * water.height), anchor: .trailing)
                }
            }
            for change in signalChanges where range.contains(Double(change.frequencyHz)) {
                let px = x(Double(change.frequencyHz))
                let isNew = change.kind == .new
                let markerColor: Color = isNew ? Color(red: 0.25, green: 0.88, blue: 0.72) : Color(red: 1.0, green: 0.45, blue: 0.45)
                line(CGPoint(x: px, y: plot.minY), CGPoint(x: px, y: water.maxY), color: markerColor.opacity(0.75), dashed: !isNew)
                label(isNew ? "▲" : "▼", CGPoint(x: px, y: plot.minY + 7), color: markerColor)
            }
            for (index, marker) in markers.enumerated() where range.contains(Double(marker.frequency)) {
                let px = x(Double(marker.frequency))
                line(CGPoint(x: px, y: plot.minY), CGPoint(x: px, y: water.maxY), color: .yellow, dashed: true)
                label("M\(index + 1)", CGPoint(x: px + 3, y: water.minY + 8), color: .yellow, anchor: .leading)
            }
            if let cursor, range.contains(Double(cursor.frequency)) {
                let px = x(Double(cursor.frequency))
                line(CGPoint(x: px, y: plot.minY), CGPoint(x: px, y: water.maxY), color: .white.opacity(0.9))
                if let row = timeline.rows.first(where: { $0.sweep.exactID == cursor.sweep.exactID }) {
                    let py = water.minY + timeline.fraction(row.end.addingTimeInterval(-row.end.timeIntervalSince(row.start) / 2)) * water.height
                    line(CGPoint(x: water.minX, y: py), CGPoint(x: water.maxX, y: py), color: .white.opacity(0.9))
                }
            }
            NativeAcceptanceMarker.draw(&context,frame:evidence,tag:markerTag)
            if sweeps.isEmpty { label("Нет измерений — выберите сеанс и начните приём", CGPoint(x: plot.midX, y: plot.midY)) }
        }
        .background(Color(red:0.035,green:0.045,blue:0.065))
        .background {if evidence != nil, acceptance?.profile.phase=="load" {NativeAcceptanceGeometry()}}
        .accessibilityLabel("Панорама частот и история водопада")
        .onChange(of: request, initial: true) { _, _ in
            coordinator.enqueue(NativeSpectrumPlotCoordinator.JobInput(
                sources: sources,
                visibleRange: range,
                fullRange: fullRange,
                sweeps: sweeps,
                selected: selected,
                bounds: bounds,
                threshold: threshold,
                reference: reference
            ))
        }
        .onDisappear {
            coordinator.stop()
        }
    }
}
