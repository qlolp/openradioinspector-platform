import Foundation
import SpektrKomandy

enum NativeDutySource: String, CaseIterable {
    case tinySA = "tinysa", rfExplorer = "rf_explorer", ardv1
    var title: String {
        switch self {
        case .tinySA: "tinySA Ultra"
        case .rfExplorer: PlatformRFExplorerConfiguration.device
        case .ardv1: "AOR AR-DV1"
        }
    }
}

struct NativeDutyPassPreview {
    let count: Int?
    let source: NativeDutySource

    init(source: NativeDutySource, project: MonitoringValue) {
        self.source = source
        let analyzer = project["profile"]["analyzer"]["settings"]
        switch source {
        case .ardv1:
            let scan = project["profile"]["receiver"]["settings"]["fast_scan"]
            if let start = scan["start_hz"].integer, let stop = scan["stop_hz"].integer, let step = scan["step_hz"].integer {
                count = try? PlatformARDV1ScopeConfiguration(startHz: Int(start), stopHz: Int(stop), stepHz: Int(step), cyclic: true).pointCount
            } else { count = nil }
        case .rfExplorer:
            if analyzer["survey_step_hz"].integer == 10_000 {
                if let low = analyzer["start_hz"].integer, let high = analyzer["stop_hz"].integer {
                    count = try? PlatformRFExplorerConfiguration.plannedSurveyTiles(startHz: Int(low), stopHz: Int(high))
                } else { count = nil }
            } else { count = 1 }
        case .tinySA:
            let bands = project["scan_plan"]["config"]["bands"].items
            var windows = 0
            for band in bands {
                if band["step_hz"].integer == 10_000 {
                    guard let points = band["points"].integer, (2...130_000).contains(points) else { count = nil; return }
                    windows += Int((points + 289) / 290)
                } else { windows += 1 }
            }
            count = max(1, windows)
        }
    }

    /// Each observation or physical analyzer window is a separate archive measurement.
    func seconds(performance: MonitoringValue) -> Double? {
        guard let count, count > 0, let elapsed = performance[source == .ardv1 ? "mean_observation_seconds" : "mean_sweep_seconds"].double,
              elapsed.isFinite, elapsed > 0 else { return nil }
        if count == 1 { return elapsed }
        guard let cadence = performance["mean_observed_cycle_seconds"].double, cadence.isFinite, cadence > 0 else { return nil }
        let total = Double(count - 1) * cadence + elapsed
        return total.isFinite ? total : nil
    }
}
