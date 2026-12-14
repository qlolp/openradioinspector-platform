import XCTest
@testable import DvoynoyObzorSession

final class NativeWizardPortsTests: XCTestCase {
    private let first = "/dev/cu.usbmodem-A"
    private let second = "/dev/cu.usbmodem-B"

    func testSuggestsOnlyOneTinySAEvenWithAnotherModem() {
        let ports = NativeWizardPorts.candidates([second, first, first], usbProducts: [
            first: "USB modem", second: " tinySA4 "
        ])
        XCTAssertEqual(ports.map(\.id), [first, second])
        XCTAssertEqual(NativeWizardPorts.suggested(ports), second)
    }

    func testAmbiguousDevicesRequireManualChoice() {
        let ports = NativeWizardPorts.candidates([first, second], usbProducts: [
            first: "tinySA4", second: "tinySA"
        ])
        XCTAssertEqual(ports.filter(\.likelyTinySA).count, 2)
        XCTAssertNil(NativeWizardPorts.suggested(ports))
    }

    func testNoBlindSelectionWhenMetadataMissingOrPortDetached() {
        XCTAssertNil(NativeWizardPorts.suggested([]))
        let ports = NativeWizardPorts.candidates([first], usbProducts: [second: "tinySA4"])
        XCTAssertEqual(ports, [NativeWizardPort(path: first, likelyTinySA: false)])
        XCTAssertNil(NativeWizardPorts.suggested(ports))
    }

    func testOnlyUSBCalloutsSurviveFiltering() {
        let custom = "/dev/cu.CustomAdapter"
        let debug = "/dev/cu.debug-console"
        let bluetooth = "/dev/cu.Bluetooth-Incoming-Port"
        let ports = NativeWizardPorts.candidates([
            debug, bluetooth, "/dev/cu.wlan", "/dev/tty.usbmodem-A", "/dev/cu.usbmodem/invalid",
            custom, "/dev/cu.usbserial-Adapter"
        ], usbProducts: [custom: "Serial adapter", debug: "tinySA4", bluetooth: "tinySA4"])
        XCTAssertEqual(ports.map(\.path), [custom, "/dev/cu.usbserial-Adapter"])
        XCTAssertNil(NativeWizardPorts.suggested(ports))
    }
}
