import XCTest
import SpektrKomandy
@testable import DvoynoyObzorSession

final class AudioCapabilityHonestyTests: XCTestCase {
    func testDecodeCapabilitiesRequireExplicitTrue() {
        let missing = NativeDecodeCapabilities(capabilities: .object(["features": .object([:])]))
        XCTAssertFalse(missing.analogAudioInputs)
        XCTAssertFalse(missing.remoteAudioStream)
        XCTAssertFalse(missing.afEvidenceExport)

        let advertised = NativeDecodeCapabilities(capabilities: .object(["features": .object([
            "analog_audio_inputs": .boolean(true),
            "remote_audio_stream": .boolean(true),
            "audio_evidence_export": .boolean(true),
        ])]))
        XCTAssertTrue(advertised.analogAudioInputs)
        XCTAssertTrue(advertised.remoteAudioStream)
        XCTAssertTrue(advertised.afEvidenceExport)
    }

    func testUnavailableAnalogInputOmitsAudioInsteadOfClearingIt() {
        let body = honestAudioConfigurationBody(
            decodeCapabilities: .init(capabilities: .object(["features": .object([:])])),
            receiverMode: "FM",
            audioEnabled: false,
            chosenDevice: nil,
            audioInputsAvailable: false,
            audioConfirmed: false,
            canConfigure: true
        )
        XCTAssertEqual(body, ["receiver_mode": .string("FM")])
        XCTAssertNil(body?["audio"])
    }

    func testAdvertisedAnalogInputSupportsExplicitDisableAndConfirmedSelection() {
        let capabilities: MonitoringValue = .object(["features": .object([
            "analog_audio_inputs": .boolean(true),
        ])])
        let disabled = honestAudioConfigurationBody(
            decodeCapabilities: .init(capabilities: capabilities),
            receiverMode: "AUTO",
            audioEnabled: false,
            chosenDevice: nil,
            audioInputsAvailable: true,
            audioConfirmed: false,
            canConfigure: true
        )
        XCTAssertEqual(disabled, ["receiver_mode": .string("AUTO"), "audio": .null])

        let device: MonitoringValue = .object(["index": .integer(3), "name": .string("Line In")])
        let selected = honestAudioConfigurationBody(
            decodeCapabilities: .init(capabilities: capabilities),
            receiverMode: "FM",
            audioEnabled: true,
            chosenDevice: device,
            audioInputsAvailable: true,
            audioConfirmed: true,
            canConfigure: true
        )
        XCTAssertEqual(selected?["audio"]?["device"], device["index"])
        XCTAssertEqual(selected?["audio"]?["name"], device["name"])
        XCTAssertEqual(selected?["audio"]?["confirm"], .boolean(true))
    }

    func testConfirmedInputIsRequiredWhenAnalogCaptureIsEnabled() {
        let body = honestAudioConfigurationBody(
            decodeCapabilities: .init(capabilities: .object(["features": .object([
                "analog_audio_inputs": .boolean(true),
            ])])),
            receiverMode: "FM",
            audioEnabled: true,
            chosenDevice: .object(["index": .integer(1), "name": .string("Input")]),
            audioInputsAvailable: true,
            audioConfirmed: false,
            canConfigure: true
        )
        XCTAssertNil(body)
    }
}
