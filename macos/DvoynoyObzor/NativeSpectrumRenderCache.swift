import CoreGraphics
import Foundation
import SpektrKomandy

/// Bounded thread-safe cache of rasterized waterfall rows for the active scale and raster window.
/// Rows are recorded as soon as they finish rasterizing so overlapping or cancelled preparations
/// never discard already-computed `CGImage` bitmaps.
final class NativeSpectrumRowStore: @unchecked Sendable {
    struct ScopeKey: Equatable, Sendable {
        let bounds: PlatformSpectrumScale
        let viewport: ClosedRange<Double>?
        let requestedRasterWidth: Int?
    }

    private struct Entry {
        let row: NativeSpectrumRenderCache.Row
        let frequenciesHz: [Int64]
        let levels: [Double]
    }

    private let lock = NSLock()
    private let capacity: Int
    private var scope: ScopeKey?
    private var entries: [PlatformExactID: Entry] = [:]
    private var order: [PlatformExactID] = []

    nonisolated init(capacity: Int = 64) {
        self.capacity = max(1, capacity)
    }

    nonisolated func row(for sweep: PlatformSweep, scope key: ScopeKey) -> NativeSpectrumRenderCache.Row? {
        lock.lock()
        defer { lock.unlock() }
        guard scope == key, let entry = entries[sweep.exactID] else { return nil }
        guard NativeSpectrumRenderCache.sameGrid(entry.frequenciesHz, sweep.frequenciesHz),
              NativeSpectrumRenderCache.sameLevels(entry.levels, sweep.levels) else {
            return nil
        }
        return entry.row
    }

    nonisolated func store(_ row: NativeSpectrumRenderCache.Row, for sweep: PlatformSweep, scope key: ScopeKey) {
        lock.lock()
        defer { lock.unlock() }
        if scope != key {
            scope = key
            entries.removeAll(keepingCapacity: true)
            order.removeAll(keepingCapacity: true)
        }
        let id = sweep.exactID
        if entries[id] == nil {
            order.append(id)
        }
        entries[id] = Entry(row: row, frequenciesHz: sweep.frequenciesHz, levels: sweep.levels)
        if order.count > capacity {
            let evicted = order.removeFirst()
            entries.removeValue(forKey: evicted)
        }
    }
}

/// Immutable drawing inputs, prepared outside MainActor. Panning transforms the
/// paths immediately; detail for the new viewport is rasterized off MainActor.
struct NativeSpectrumRenderCache: @unchecked Sendable {
    struct Row: @unchecked Sendable {
        let id:PlatformExactID
        let lower:Double
        let upper:Double
        let image:CGImage
    }
    private static let sRGBColorSpace = CGColorSpace(name: CGColorSpace.sRGB)!

    var rows:[Row]=[]
    var rowByID:[PlatformExactID:Row]=[:]
    var bounds:PlatformSpectrumScale?
    var selectedID:PlatformExactID?
    var lower=0.0,upper=1.0
    var current:CGPath?,minimum:CGPath?,maximum:CGPath?,reference:CGPath?
    var minimumLevels:[Double]=[],maximumLevels:[Double]=[]
    var thresholdPoints:[CGPoint]=[]
    var peakCandidates:[Int]=[]
    var rasterizedRows=0
    var viewport:ClosedRange<Double>?
    private var sourceIDs:[PlatformExactID]=[]
    private var referenceID:PlatformExactID?
    private var threshold:Double?
    private var requestedRasterWidth:Int?

    nonisolated fileprivate static func sameGrid(_ a: [Int64], _ b: [Int64]) -> Bool {
        guard a.count == b.count else { return false }
        let shared = a.withUnsafeBufferPointer { ap in
            b.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
        return shared || a == b
    }

    nonisolated fileprivate static func sameLevels(_ a: [Double], _ b: [Double]) -> Bool {
        guard a.count == b.count else { return false }
        let shared = a.withUnsafeBufferPointer { ap in
            b.withUnsafeBufferPointer { bp in ap.baseAddress != nil && ap.baseAddress == bp.baseAddress }
        }
        return shared || a == b
    }

    nonisolated static func prepare(_ sweeps:[PlatformSweep],selected:PlatformSweep?,bounds:PlatformSpectrumScale?,
        threshold:Double?=nil,reference:PlatformSweep?=nil,viewport:ClosedRange<Double>?=nil,
        rasterWidth:Int?=nil,previous:Self=Self(),rowStore:NativeSpectrumRowStore?=nil) throws -> Self {
        let ids=sweeps.map(\.exactID)
        let sameGeometry=previous.bounds==bounds && previous.sourceIDs==ids && previous.selectedID==selected?.exactID
            && previous.referenceID==reference?.exactID && previous.threshold==threshold
        var result=sameGeometry ? previous:Self()
        result.rows=[];result.rowByID=[:];result.rasterizedRows=0;result.bounds=bounds;result.viewport=viewport
        result.sourceIDs=ids;result.referenceID=reference?.exactID;result.threshold=threshold
        result.requestedRasterWidth=rasterWidth
        guard let bounds else{return result}
        let storeScope=NativeSpectrumRowStore.ScopeKey(bounds:bounds,viewport:viewport,requestedRasterWidth:rasterWidth)
        let reusable=previous.bounds==bounds && previous.viewport==viewport && previous.requestedRasterWidth==rasterWidth
            ? previous.rowByID:[:]
        result.rows.reserveCapacity(sweeps.count)
        result.rowByID.reserveCapacity(sweeps.count)
        for sweep in sweeps {
            try Task.checkCancellation()
            let exactID=sweep.exactID
            if let old=reusable[exactID] {
                result.rows.append(old)
                result.rowByID[exactID]=old
            } else if let cached=rowStore?.row(for:sweep,scope:storeScope) {
                result.rows.append(cached)
                result.rowByID[exactID]=cached
            } else if let row=try raster(sweep,bounds:bounds,viewport:viewport,width:rasterWidth) {
                rowStore?.store(row,for:sweep,scope:storeScope)
                result.rows.append(row)
                result.rowByID[exactID]=row
                result.rasterizedRows+=1
            }
        }
        if sameGeometry {return result}
        guard let selected,let first=selected.frequenciesHz.first,let last=selected.frequenciesHz.last else{return result}
        result.selectedID=selected.exactID;result.lower=Double(first);result.upper=max(Double(first)+1,Double(last))
        var low=selected.levels,high=selected.levels
        let count=low.count
        for sweep in sweeps where sweep.levels.count==count && sameGrid(sweep.frequenciesHz,selected.frequenciesHz) {
            try Task.checkCancellation()
            sweep.levels.withUnsafeBufferPointer { src in
                low.withUnsafeMutableBufferPointer { lowPtr in
                    high.withUnsafeMutableBufferPointer { highPtr in
                        for i in 0..<count {
                            let v=src[i]
                            if v<lowPtr[i] {lowPtr[i]=v}
                            if v>highPtr[i] {highPtr[i]=v}
                        }
                    }
                }
            }
        }
        result.minimumLevels=low;result.maximumLevels=high
        let spanX=result.upper-result.lower
        let lowerX=result.lower
        var xs=[Double](repeating:0,count:count)
        selected.frequenciesHz.withUnsafeBufferPointer { freqPtr in
            xs.withUnsafeMutableBufferPointer { xPtr in
                for i in 0..<count {
                    xPtr[i]=(Double(freqPtr[i])-lowerX)/spanX
                }
            }
        }
        func point(_ i:Int,_ value:Double)->CGPoint {
            CGPoint(x:xs[i],y:-bounds.fraction(value))
        }
        func path(_ values:[Double])->CGPath {
            let p=CGMutablePath()
            values.withUnsafeBufferPointer { valPtr in
                xs.withUnsafeBufferPointer { xPtr in
                    for i in 0..<valPtr.count {
                        let pt=CGPoint(x:xPtr[i],y:-bounds.fraction(valPtr[i]))
                        if i==0 {p.move(to:pt)} else {p.addLine(to:pt)}
                    }
                }
            }
            return p.copy()!
        }
        result.current=path(selected.levels);result.minimum=path(low);result.maximum=path(high)
        if let reference,reference.levels.count==count,sameGrid(reference.frequenciesHz,selected.frequenciesHz),reference.levelUnit==selected.levelUnit {
            result.reference=path(reference.levels)
        }
        let levels=selected.levels
        if let threshold {
            var points:[CGPoint]=[]
            levels.withUnsafeBufferPointer { valPtr in
                for i in 0..<valPtr.count where valPtr[i]>threshold {
                    points.append(point(i,valPtr[i]))
                }
            }
            result.thresholdPoints=points
        }
        var candidates:[Int]=[]
        levels.withUnsafeBufferPointer { valPtr in
            let n=valPtr.count
            for i in 0..<n {
                if (i==0 || valPtr[i]>valPtr[i-1]) && (i==n-1 || valPtr[i]>=valPtr[i+1]) {
                    candidates.append(i)
                }
            }
        }
        candidates.sort{levels[$0]==levels[$1] ? $0<$1:levels[$0]>levels[$1]}
        result.peakCandidates=candidates
        return result
    }
    nonisolated private static func raster(_ sweep:PlatformSweep,bounds:PlatformSpectrumScale,viewport:ClosedRange<Double>?,width requestedWidth:Int?) throws -> Row? {
        guard let first=sweep.frequenciesHz.first,let last=sweep.frequenciesHz.last else{return nil}
        let lower=viewport?.lowerBound ?? Double(first),upper=viewport?.upperBound ?? max(Double(first)+1,Double(last))
        guard lower.isFinite,upper.isFinite,upper>lower else{return nil}
        let width=requestedWidth.map {min(12_288,max(1,$0))} ?? min(4096,max(1024,sweep.levels.count))
        var maxima=[Double](repeating:-Double.infinity,count:width)
        try sweep.frequenciesHz.withUnsafeBufferPointer { freqPtr in
            try sweep.levels.withUnsafeBufferPointer { levelPtr in
                let binCount=levelPtr.count
                func lowerBound(_ frequency:Double)->Int {
                    var low=0,high=freqPtr.count
                    while low<high {
                        let middle=low+(high-low)/2
                        if Double(freqPtr[middle])<frequency {low=middle+1}else{high=middle}
                    }
                    return low
                }
                // Include the adjacent centers: their bins can overlap the viewport.
                let start=max(0,lowerBound(lower)-1),end=min(binCount,lowerBound(upper)+1)
                let span=upper-lower,widthDouble=Double(width)
                try maxima.withUnsafeMutableBufferPointer { maxPtr in
                    for i in start..<end {
                        if i%256==0 {try Task.checkCancellation()}
                        let f=Double(freqPtr[i])
                        let low=i==0 ? f:(Double(freqPtr[i-1])+f)/2
                        let high=binCount==1 ? f+1:(i==binCount-1 ? f:(Double(freqPtr[i+1])+f)/2)
                        let clippedLow=max(low,lower),clippedHigh=min(high,upper)
                        guard clippedHigh>clippedLow else{continue}
                        let a=max(0,min(width-1,Int(floor((clippedLow-lower)/span*widthDouble))))
                        let b=max(a,min(width-1,Int(ceil((clippedHigh-lower)/span*widthDouble))-1))
                        let level=levelPtr[i]
                        for x in a...b {
                            if level>maxPtr[x] {maxPtr[x]=level}
                        }
                    }
                }
            }
        }
        var pixelData=Data(count:width*4)
        pixelData.withUnsafeMutableBytes { rawBuffer in
            guard let bytes=rawBuffer.bindMemory(to:UInt8.self).baseAddress else{return}
            maxima.withUnsafeBufferPointer { maxPtr in
                var hasLast=false
                var lastBits:UInt64=0
                var lastR:UInt8=0,lastG:UInt8=0,lastB:UInt8=0
                for column in 0..<width {
                    let value=maxPtr[column]
                    if !value.isFinite {continue}
                    let bits=value.bitPattern
                    if !hasLast || bits != lastBits {
                        let color=WaterfallPalette.color(bounds.fraction(value))
                        lastR=UInt8((color.red*255).rounded())
                        lastG=UInt8((color.green*255).rounded())
                        lastB=UInt8((color.blue*255).rounded())
                        lastBits=bits
                        hasLast=true
                    }
                    let offset=column*4
                    bytes[offset]=lastR
                    bytes[offset+1]=lastG
                    bytes[offset+2]=lastB
                    bytes[offset+3]=255
                }
            }
        }
        guard let provider=CGDataProvider(data:pixelData as CFData),
            let image=CGImage(width:width,height:1,bitsPerComponent:8,bitsPerPixel:32,bytesPerRow:width*4,
                space:sRGBColorSpace,bitmapInfo:CGBitmapInfo(rawValue:CGImageAlphaInfo.premultipliedLast.rawValue),
                provider:provider,decode:nil,shouldInterpolate:false,intent:.defaultIntent) else{return nil}
        return Row(id:sweep.exactID,lower:lower,upper:upper,image:image)
    }
}
