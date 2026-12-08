import CoreGraphics
import Foundation
import XCTest
import SpektrKomandy
@testable import DvoynoyObzorSession

final class NativeSpectrumRenderCacheTests: XCTestCase {
    private func sweep(_ id:String, frequencies:[Int64]=[100,200,300],levels:[Double]=[-100,-50,-80]) throws -> PlatformSweep {
        let data=try JSONSerialization.data(withJSONObject:["id":id,"session_id":"s","stream_id":"t","level_unit":"dBm",
            "frequencies_hz":frequencies,"levels":levels,"interval":["started_at":"2026-11-16T00:00:00Z","ended_at":"2026-11-16T00:00:01Z"]])
        let decoder=JSONDecoder();decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(PlatformSweep.self,from:data)
    }
    func testAppendingOneSweepReusesUnchangedWaterfallImagesAndEvictsOldRows() throws {
        let a=try sweep("a"),b=try sweep("b"),c=try sweep("c")
        let bounds=try XCTUnwrap(PlatformSpectrumScale(lower:-120,upper:0))
        let first=try NativeSpectrumRenderCache.prepare([a,b],selected:b,bounds:bounds)
        let next=try NativeSpectrumRenderCache.prepare([b,c],selected:c,bounds:bounds,previous:first)
        XCTAssertEqual(next.rows.map(\.id),[b.exactID,c.exactID])
        XCTAssertTrue(first.rows[1].image === next.rows[0].image)
        XCTAssertEqual(next.rasterizedRows,1)
        let same=try NativeSpectrumRenderCache.prepare([b,c],selected:c,bounds:bounds,previous:next)
        XCTAssertEqual(same.rasterizedRows,0)
    }
    func testEnvelopeUsesOnlyTheSelectedGridAndKeepsRawPeaks() throws {
        let a=try sweep("a",levels:[-90,-50,-80]),b=try sweep("b",levels:[-100,-40,-70])
        let unrelated=try sweep("other",frequencies:[101,201,301],levels:[0,0,0])
        let cache=try NativeSpectrumRenderCache.prepare([a,b,unrelated],selected:b,
            bounds:PlatformSpectrumScale(lower:-120,upper:0))
        XCTAssertEqual(cache.minimumLevels,[-100,-50,-80]);XCTAssertEqual(cache.maximumLevels,[-90,-40,-70])
        XCTAssertEqual(b.levels,[-100,-40,-70]);XCTAssertNotNil(cache.current)
    }
    func testExactIDsAndChangedScaleDoNotReuseTheWrongRaster() throws {
        let a=try sweep("trace-\u{00e9}"),b=try sweep("trace-e\u{0301}")
        let first=try NativeSpectrumRenderCache.prepare([a],selected:a,bounds:PlatformSpectrumScale(lower:-120,upper:0))
        let next=try NativeSpectrumRenderCache.prepare([b],selected:b,bounds:first.bounds,previous:first)
        XCTAssertEqual(next.rasterizedRows,1);XCTAssertFalse(first.rows[0].image === next.rows[0].image)
        let rescaled=try NativeSpectrumRenderCache.prepare([a],selected:a,
            bounds:PlatformSpectrumScale(lower:-100,upper:0),previous:first)
        XCTAssertEqual(rescaled.rasterizedRows,1)
    }
    func testRasterReductionKeepsGlobalPeakIncludingFinalBin() throws {
        let count=8193
        let a=try sweep("large",frequencies:(0..<count).map(Int64.init),
            levels:Array(repeating:-100,count:count-1)+[0])
        let cache=try NativeSpectrumRenderCache.prepare([a],selected:a,bounds:PlatformSpectrumScale(lower:-100,upper:0))
        let image=try XCTUnwrap(cache.rows.first?.image)
        XCTAssertLessThanOrEqual(image.width,4096)
        let bytes=try XCTUnwrap(image.dataProvider?.data) as Data
        XCTAssertEqual(Array(bytes.suffix(4)),[252,255,163,255])
    }
    func testGlobalRasterDoesNotFloodTheLowBinWithItsNeighborPeak() throws {
        let source=try sweep("three",levels:[-100,0,-100])
        let cache=try NativeSpectrumRenderCache.prepare([source],selected:source,
            bounds:PlatformSpectrumScale(lower:-100,upper:0))
        let image=try XCTUnwrap(cache.rows.first?.image)
        let bytes=try XCTUnwrap(image.dataProvider?.data) as Data
        XCTAssertEqual(Array(bytes.prefix(4)),[0,0,5,255])
        XCTAssertEqual(Array(bytes.suffix(4)),[0,0,5,255])
    }
    func testZoomRecoversLowAndHighBinsAndReusesOnlyMatchingViewport() throws {
        let source=try sweep("three",levels:[-100,0,-100])
        let bounds=PlatformSpectrumScale(lower:-100,upper:0)
        let full=try NativeSpectrumRenderCache.prepare([source],selected:source,bounds:bounds)
        let low=try NativeSpectrumRenderCache.prepare([source],selected:source,bounds:bounds,viewport:100...120,previous:full)
        let high=try NativeSpectrumRenderCache.prepare([source],selected:source,bounds:bounds,viewport:180...220,previous:low)
        XCTAssertEqual(low.rows[0].lower,100);XCTAssertEqual(low.rows[0].upper,120)
        for (cache,color) in [(low,[UInt8](arrayLiteral:0,0,5,255)),(high,[252,255,163,255])] {
            let bytes=try XCTUnwrap(cache.rows[0].image.dataProvider?.data) as Data
            for i in stride(from:0,to:bytes.count,by:4) {XCTAssertEqual(Array(bytes[i..<i+4]),color)}
        }
        XCTAssertTrue(low.current === high.current) // Zoom does not rebuild source paths/envelopes.
        let same=try NativeSpectrumRenderCache.prepare([source],selected:source,bounds:bounds,viewport:180...220,previous:high)
        XCTAssertEqual(same.rasterizedRows,0);XCTAssertTrue(same.rows[0].image === high.rows[0].image)
    }
    func testNarrowZoomOnLargeIrregularGridDoesNotImportAnOutsidePeak() throws {
        let count=8193
        var frequencies=(0..<count).map{Int64($0*10)};frequencies[count-1]+=1000
        var levels=Array(repeating:-100.0,count:count);levels[100]=0;levels[count-1]=0
        let source=try sweep("irregular",frequencies:frequencies,levels:levels)
        let bounds=PlatformSpectrumScale(lower:-100,upper:0)
        let full=try NativeSpectrumRenderCache.prepare([source],selected:source,bounds:bounds)
        let zoom=try NativeSpectrumRenderCache.prepare([source],selected:source,bounds:bounds,viewport:1016...1024,previous:full)
        let bytes=try XCTUnwrap(zoom.rows[0].image.dataProvider?.data) as Data
        for i in stride(from:0,to:bytes.count,by:4) {XCTAssertEqual(Array(bytes[i..<i+4]),[0,0,5,255])}
        XCTAssertEqual(Array((try XCTUnwrap(full.rows[0].image.dataProvider?.data) as Data).suffix(4)),[252,255,163,255])
    }

    func testRowStoreRetainsCompletedRastersWithoutAliasingUnicodeOrChangedLevels() throws {
        let store = NativeSpectrumRowStore(capacity: 8)
        let bounds = try XCTUnwrap(PlatformSpectrumScale(lower: -120, upper: 0))
        let nfc = try sweep("trace-\u{00e9}", levels: [-100, -50, -80])
        let nfd = try sweep("trace-e\u{0301}", levels: [-100, -20, -80])
        let c = try sweep("trace-c", levels: [-90, -40, -70])

        let first = try NativeSpectrumRenderCache.prepare(
            [nfc, nfd], selected: nfd, bounds: bounds, viewport: 100...300, rasterWidth: 2048, rowStore: store
        )
        XCTAssertEqual(first.rasterizedRows, 2)
        XCTAssertNotNil(first.rowByID[nfc.exactID])
        XCTAssertNotNil(first.rowByID[nfd.exactID])
        XCTAssertFalse(first.rowByID[nfc.exactID]?.image === first.rowByID[nfd.exactID]?.image)

        // Even with an empty `previous` (as after a cancelled task), already-rasterized rows are reused.
        let recovered = try NativeSpectrumRenderCache.prepare(
            [nfc, nfd, c], selected: c, bounds: bounds, viewport: 100...300, rasterWidth: 2048,
            previous: NativeSpectrumRenderCache(), rowStore: store
        )
        XCTAssertEqual(recovered.rasterizedRows, 1)
        XCTAssertTrue(recovered.rowByID[nfc.exactID]?.image === first.rowByID[nfc.exactID]?.image)
        XCTAssertTrue(recovered.rowByID[nfd.exactID]?.image === first.rowByID[nfd.exactID]?.image)

        // Same ID with modified levels must never reuse stale pixels.
        let mutated = try sweep("trace-\u{00e9}", levels: [0, 0, 0])
        let refreshed = try NativeSpectrumRenderCache.prepare(
            [mutated], selected: mutated, bounds: bounds, viewport: 100...300, rasterWidth: 2048,
            previous: NativeSpectrumRenderCache(), rowStore: store
        )
        XCTAssertEqual(refreshed.rasterizedRows, 1)
        XCTAssertFalse(refreshed.rowByID[mutated.exactID]?.image === first.rowByID[nfc.exactID]?.image)
    }

    func testNativeSpectrumFrameFastPathMatchesReferenceMathAndFallbackGrids() throws {
        let grid: [Int64] = [100_000_000, 100_025_000, 100_050_000, 100_075_000, 100_100_000]
        let s1 = try sweep("s1", frequencies: grid, levels: [-95, -75, -72, -92, -88])
        let s2 = try sweep("s2", frequencies: grid, levels: [-98, -85, -65, -90, -78])
        let s3 = try sweep("s3", frequencies: grid, levels: [-91, -79, -84, -89, -76])
        let sweeps = [s1, s2, s3]
        let threshold = -80.0

        let frame = try NativeSpectrumFrame(sweeps: sweeps, threshold: threshold)

        var referenceEnvelope = TraceEnvelope()
        var referenceRows: [Exceedance] = []
        var referenceHistory = WaterfallHistory(capacity: PlatformSpectrumPresentation.capacity)
        for item in sweeps {
            let bins = zip(item.frequenciesHz, item.levels).map { LevelBin(frequency: $0, level: $1) }
            referenceEnvelope.absorb(bins)
            referenceRows = ExceedanceList.update(existing: referenceRows, bins: bins, threshold: threshold)
            referenceHistory.absorb(bins)
        }
        XCTAssertEqual(frame.minimum, referenceEnvelope.minimumSeries().map { PlotPoint(x: Double($0.frequency) / 1_000_000, y: $0.level) })
        XCTAssertEqual(frame.maximum, referenceEnvelope.maximumSeries().map { PlotPoint(x: Double($0.frequency) / 1_000_000, y: $0.level) })
        XCTAssertEqual(frame.current, zip(s3.frequenciesHz, s3.levels).map { PlotPoint(x: Double($0) / 1_000_000, y: $1) })
        XCTAssertEqual(frame.rows, referenceRows)
        XCTAssertEqual(frame.waterfall, referenceHistory)

        // Duplicate-frequency grid exercises the fallback path without dropping bins.
        let dup = try sweep("dup", frequencies: [100, 100, 200], levels: [-90, -60, -85])
        let fallback = try NativeSpectrumFrame(sweeps: [dup], threshold: -80)
        XCTAssertEqual(fallback.current.count, 3)
        XCTAssertEqual(fallback.minimum.count, 2)
        XCTAssertEqual(fallback.maximum.map(\.y), [-60, -85])
        XCTAssertEqual(fallback.rows.count, 1)
    }

    @MainActor
    func testPlotCoordinatorCoalesces60HzPanAnd10HzSweepBurstWithoutSnowball() async throws {
        let count = 4096
        let frequencies = (0..<count).map { Int64(88_000_000 + $0 * 5_000) }
        let fullLower = Double(frequencies.first!)
        let fullUpper = Double(frequencies.last!)
        let fullRange = fullLower...fullUpper
        let bounds = try XCTUnwrap(PlatformSpectrumScale(lower: -120, upper: -10))

        var window: [PlatformSweep] = []
        for idx in 0..<40 {
            var levels = [Double](repeating: -95.0, count: count)
            levels[(idx * 97) % count] = -42.0
            window.append(try sweep("w-\(idx)", frequencies: frequencies, levels: levels))
        }

        let coordinator = NativeSpectrumPlotCoordinator()
        let span = (fullUpper - fullLower) * 0.5
        // Simulate crossing the raster window boundary during a rapid 60 Hz pan burst + new 10 Hz sweep.
        var lastRange = fullLower...(fullLower + span)
        for step in 0..<25 {
            let shift = (fullUpper - fullLower - span) * Double(step) / 24.0
            lastRange = (fullLower + shift)...(fullLower + shift + span)
            if step == 12 {
                var levels = [Double](repeating: -94.0, count: count)
                levels[2048] = -35.0
                window.removeFirst()
                window.append(try sweep("w-40", frequencies: frequencies, levels: levels))
            }
            let selected = window.last
            let sources = NativeSpectrumPlotSources(
                ids: window.map(\.exactID),
                selected: selected?.exactID,
                bounds: bounds,
                threshold: -80,
                reference: nil
            )
            coordinator.enqueue(.init(
                sources: sources,
                visibleRange: lastRange,
                fullRange: fullRange,
                sweeps: window,
                selected: selected,
                bounds: bounds,
                threshold: -80,
                reference: nil
            ))
        }

        let expectedSources = NativeSpectrumPlotSources(
            ids: window.map(\.exactID),
            selected: window.last?.exactID,
            bounds: bounds,
            threshold: -80,
            reference: nil
        )
        for _ in 0..<200 {
            if let done = coordinator.preparedRequest,
               done.sources == expectedSources,
               let raster = done.raster,
               raster.range.contains(lastRange.lowerBound),
               raster.range.contains(lastRange.upperBound) {
                break
            }
            try await Task.sleep(nanoseconds: 5_000_000)
        }
        let finished = try XCTUnwrap(coordinator.preparedRequest)
        XCTAssertEqual(finished.sources, expectedSources)
        let covering = try XCTUnwrap(finished.raster)
        XCTAssertTrue(covering.range.contains(lastRange.lowerBound))
        XCTAssertTrue(covering.range.contains(lastRange.upperBound))
        XCTAssertEqual(coordinator.prepared.rows.count, 40)
        XCTAssertEqual(coordinator.prepared.rowByID.count, 40)
    }
}
