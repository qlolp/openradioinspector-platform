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
