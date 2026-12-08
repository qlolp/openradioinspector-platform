import Foundation
import SpektrKomandy

/// Local rendering adapter; scientific analyses continue to use the core APIs.
/// The existing envelope/legacy threshold display is kept without changing raw bins.
struct NativeSpectrumFrame: Sendable {
    let current: [PlotPoint]
    let minimum: [PlotPoint]
    let maximum: [PlotPoint]
    let rows: [Exceedance]
    let waterfall: WaterfallHistory

    init(sweeps: [PlatformSweep], threshold: Double) throws {
        var history = WaterfallHistory(capacity: PlatformSpectrumPresentation.capacity)
        guard let firstSweep = sweeps.first, let lastSweep = sweeps.last else {
            current = []; minimum = []; maximum = []; rows = []; waterfall = history
            return
        }
        let grid = firstSweep.frequenciesHz
        let count = grid.count
        let strictlyIncreasing = count == firstSweep.levels.count && grid.withUnsafeBufferPointer { ptr -> Bool in
            guard ptr.count > 0 else { return false }
            for i in 1..<ptr.count where ptr[i - 1] >= ptr[i] { return false }
            return true
        }
        let uniformGrid = strictlyIncreasing && sweeps.dropFirst().allSatisfy { sweep in
            sweep.levels.count == count && Self.sameGrid(sweep.frequenciesHz, grid)
        }
        if uniformGrid {
            var minLevels = firstSweep.levels
            var maxLevels = firstSweep.levels
            var found: [Exceedance] = []
            for (offset, sweep) in sweeps.enumerated() {
                try Task.checkCancellation()
                if offset > 0 {
                    sweep.levels.withUnsafeBufferPointer { src in
                        minLevels.withUnsafeMutableBufferPointer { low in
                            maxLevels.withUnsafeMutableBufferPointer { high in
                                for i in 0..<count {
                                    let v = src[i]
                                    low[i] = Swift.min(low[i], v)
                                    high[i] = Swift.max(high[i], v)
                                }
                            }
                        }
                    }
                }
                found = ExceedanceList.update(
                    existing: found,
                    frequenciesHz: sweep.frequenciesHz,
                    levels: sweep.levels,
                    threshold: threshold
                )
                history.absorb(frequencies: sweep.frequenciesHz, levels: sweep.levels)
            }
            let mhz = grid.map { Double($0) / 1_000_000 }
            func makePoints(_ levels: [Double]) -> [PlotPoint] {
                var points: [PlotPoint] = []
                points.reserveCapacity(count)
                for i in 0..<count {
                    points.append(PlotPoint(x: mhz[i], y: levels[i]))
                }
                return points
            }
            current = makePoints(lastSweep.levels)
            minimum = makePoints(minLevels)
            maximum = makePoints(maxLevels)
            rows = found
            waterfall = history
            return
        }

        var envelope = TraceEnvelope(), found: [Exceedance] = []
        for sweep in sweeps {
            try Task.checkCancellation()
            let bins = zip(sweep.frequenciesHz, sweep.levels).map { LevelBin(frequency: $0, level: $1) }
            envelope.absorb(bins)
            found = ExceedanceList.update(
                existing: found,
                frequenciesHz: sweep.frequenciesHz,
                levels: sweep.levels,
                threshold: threshold
            )
            history.absorb(frequencies: sweep.frequenciesHz, levels: sweep.levels)
        }
        func plot(_ bins: [LevelBin]) -> [PlotPoint] { bins.map { PlotPoint(x: Double($0.frequency) / 1_000_000, y: $0.level) } }
        current = zip(lastSweep.frequenciesHz, lastSweep.levels).map { PlotPoint(x: Double($0) / 1_000_000, y: $1) }
        minimum = plot(envelope.minimumSeries()); maximum = plot(envelope.maximumSeries())
        rows = found; waterfall = history
    }

    private static func sameGrid(_ a: [Int64], _ b: [Int64]) -> Bool {
        guard a.count == b.count else { return false }
        let shared = a.withUnsafeBufferPointer { ap in
            b.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
        return shared || a == b
    }
}
