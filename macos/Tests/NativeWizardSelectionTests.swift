import XCTest
import SpektrKomandy
@testable import DvoynoyObzorSession

final class NativeWizardSelectionTests: XCTestCase {
    private let first = NativeWizardPort(path: "/dev/cu.usbmodem-A", likelyTinySA: true)
    private let second = NativeWizardPort(path: "/dev/cu.usbmodem-B", likelyTinySA: true)

    func testGuidedLaunchKeepsOtherBundlesAndAcceptanceIndependent() {
        XCTAssertEqual(NativeWizardRoute.initial(namespace: "ZS407Guard", isRC: false, acceptance: false), .setup)
        XCTAssertEqual(NativeWizardRoute.initial(namespace: "ZS407Guard", isRC: true, acceptance: false), .console)
        XCTAssertEqual(NativeWizardRoute.initial(namespace: "ZS407Guard", isRC: false, acceptance: true), .console)
        XCTAssertEqual(NativeWizardRoute.initial(namespace: "RFExplorer", isRC: false, acceptance: false), .console)
        XCTAssertEqual(NativeWizardRoute.initial(namespace: nil, isRC: false, acceptance: false), .console)
    }

    func testFullSurveyRequiresExplicitConsentAndKeepsBothEndpoints() throws {
        var choice = NativeWizardSelection()
        choice.review()
        XCTAssertFalse(choice.choosingRange)
        choice.refresh([first])
        XCTAssertThrowsError(try choice.plan())
        choice.review()
        XCTAssertThrowsError(try choice.plan())
        choice.ultra = true
        choice.refresh([first])
        let plan = try choice.plan()
        XCTAssertEqual(plan.startHz, 100_000)
        XCTAssertEqual(plan.stopHz, 6_000_000_000)
        XCTAssertEqual(plan.rbwHz, 850_000)
        XCTAssertEqual(plan.points, 10_001)
        XCTAssertEqual(plan.learn, 12)
        XCTAssertEqual(plan.marginDb, 15)
        XCTAssertTrue(plan.ultra)
        choice.back()
        choice.review()
        XCTAssertFalse(choice.canStart)
    }

    func testFMNeverTurnsOnUltraOrPreservesPreviousConsent() throws {
        var choice = NativeWizardSelection()
        choice.refresh([first])
        choice.review()
        choice.ultra = true
        choice.choose(.fm)
        XCTAssertFalse(choice.ultra)
        let fm = try choice.plan()
        XCTAssertEqual(fm.startHz, 88_000_000)
        XCTAssertEqual(fm.stopHz, 108_000_000)
        XCTAssertEqual(fm.points, 201)
        XCTAssertFalse(fm.ultra)
        choice.choose(.full)
        XCTAssertThrowsError(try choice.plan())
    }

    func testProfileSupportsLongTrainingAndValidatesRulesBeforeStarting() throws {
        var choice = NativeWizardSelection()
        choice.refresh([first])
        choice.review()
        XCTAssertThrowsError(try choice.plan(learn: 170))
        choice.ultra = true
        for count in [12, 30, 90, 170] { XCTAssertEqual(try choice.plan(learn: count).learn, count) }
        let plan = try choice.plan()
        var draft = NativeWizardProfile()
        draft.site = "  Кабинет "
        draft.priority = "2442,01"
        var rule = NativeWizardRule()
        rule.name = " Контроль "
        rule.start = "2432,25"
        rule.stop = "2452.5"
        rule.limit = "−55,5"
        draft.rules = [rule]
        let new = try draft.monitor(plan: plan, prior: nil)
        XCTAssertEqual(new.site, "Кабинет")
        XCTAssertEqual(new.priorityHz, 2_442_010_000)
        XCTAssertEqual(new.rules.first?.limitDbm, -55.5)
        XCTAssertEqual(new.rules.first?.startHz, 2_432_250_000)
        XCTAssertEqual(new.rules.first?.stopHz, 2_452_500_000)
        XCTAssertEqual(new.rules.first?.name, "Контроль")
        XCTAssertFalse(new.reuse)
        XCTAssertEqual(try draft.monitor(plan: plan, prior: nil).reference, new.reference)
        XCTAssertNotEqual(try NativeWizardProfile().monitor(plan: plan, prior: nil).reference, new.reference)
        draft.priority = "6000,1"
        XCTAssertThrowsError(try draft.monitor(plan: plan, prior: nil))
        draft.priority = ""
        draft.rules[0].limit = "nan"
        XCTAssertThrowsError(try draft.monitor(plan: plan, prior: nil))
        draft.rules[0].limit = "-60"
        draft.rules[0].stop = "2452,1234567"
        XCTAssertThrowsError(try draft.monitor(plan: plan, prior: nil))
    }

    func testVisitUsesMatchingPlacePlanAndVerifiedCompletedTrainingOnly() throws {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let id = UUID().uuidString.lowercased()
        let session = try decoder.decode(PlatformSession.self, from: Data("""
        {"id":"room-1","created_at":"2026-12-14T13:00:00Z","name":"Охрана tinySA · мастер · Дом","state":"completed",
         "streams":[{"id":"stream","device":"tinySA","role":"spectrum_analyzer","level_unit":"dBm","state":"disconnected",
         "capabilities":["sweep"],"settings":{"adapter":"tinysa-serial","receive_profile":"\(PlatformTinySAProfile.zs407.rawValue)",
         "period_s":0.05,"zs407_survey":{"start_hz":88000000,"stop_hz":108000000,"step_hz":100000,"rbw_hz":30000,
         "ultra":false,"learn":30,"margin_db":15},"zs407_monitor":{"version":1,"site":"Дом","reuse":false,
         "reference":"\(id)","rules":[{"kind":"watch","name":"FM","start_hz":98000000,"stop_hz":99000000,"limit_dbm":-60}]}}}]}
        """.utf8))
        XCTAssertNil(NativeWizardVisit(session, range: .full))
        let visit = try XCTUnwrap(NativeWizardVisit(session, range: .fm))
        func frame(_ phase: String, stream: String = "stream", simulated: Bool = false) throws -> PlatformSweep {
            try decoder.decode(PlatformSweep.self, from: Data("""
            {"id":"s","session_id":"room-1","stream_id":"\(stream)","interval":{"started_at":"2026-12-14T13:01:00Z",
             "ended_at":"2026-12-14T13:01:02Z"},"frequencies_hz":[88000000,88100000],"levels":[-80,-78],"level_unit":"dBm",
             "settings":{"simulated":\(simulated),"smart_guard":{"phase":"\(phase)"}}}
            """.utf8))
        }
        XCTAssertNil(visit.phase(nil))
        XCTAssertNil(visit.phase(try frame("learning")))
        XCTAssertNil(visit.phase(try frame("armed", stream: "other")))
        XCTAssertNil(visit.phase(try frame("armed", simulated: true)))
        XCTAssertEqual(visit.phase(try frame("armed")), "armed")
        XCTAssertEqual(visit.phase(try frame("partial")), "partial")
        var profile = NativeWizardProfile(latest: visit)
        XCTAssertEqual(profile.site, "Дом")
        XCTAssertEqual(profile.rules.first?.kind, .watch)
        let fresh = try profile.monitor(plan: visit.plan, prior: nil)
        XCTAssertNotEqual(fresh.reference, id)
        profile.referenceID = visit.id
        XCTAssertThrowsError(try profile.monitor(plan: visit.plan, prior: nil))
        let reuse = try profile.monitor(plan: visit.plan, prior: visit)
        XCTAssertTrue(reuse.reuse)
        XCTAssertEqual(reuse.reference, id)
        XCTAssertEqual(reuse.rules, visit.monitor.rules)
        XCTAssertThrowsError(try profile.monitor(plan: NativeWizardSelection.Range.fm.grid(learn: 12), prior: visit))
        profile.site = "Офис"
        XCTAssertThrowsError(try profile.monitor(plan: visit.plan, prior: visit))
    }

    func testRemovalReplacementAndAmbiguityReturnToDeviceStep() {
        for change in [[], [second], [first, second]] {
            var choice = NativeWizardSelection()
            choice.refresh([first])
            choice.review()
            choice.ultra = true
            choice.refresh(change)
            XCTAssertFalse(choice.choosingRange)
            XCTAssertFalse(choice.ultra)
            XCTAssertThrowsError(try choice.plan())
        }
    }

    func testSelectingBetweenCandidatesBindsOnlyTheChosenPort() throws {
        var choice = NativeWizardSelection()
        choice.refresh([first, second])
        XCTAssertNil(choice.port)
        choice.select(second.path)
        choice.review()
        choice.ultra = true
        choice.refresh([second, first])
        XCTAssertEqual(choice.port, second)
        XCTAssertTrue(choice.canStart)
        choice.refresh([first])
        XCTAssertEqual(choice.port, first)
        XCTAssertFalse(choice.canStart)
        XCTAssertFalse(choice.ultra)
    }
}
