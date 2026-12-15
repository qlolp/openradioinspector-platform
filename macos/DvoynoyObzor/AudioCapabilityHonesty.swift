import Foundation
import SpektrKomandy

func audioFeatureEnabled(_ capabilities: MonitoringValue, _ name: String) -> Bool {
    capabilities["features"][name].bool == true
}

func honestAudioConfigurationBody(
    capabilities: MonitoringValue,
    receiverMode: String,
    audioEnabled: Bool,
    chosenDevice: MonitoringValue?,
    audioInputsAvailable: Bool,
    audioConfirmed: Bool,
    canConfigure: Bool
) -> [String: MonitoringValue]? {
    guard canConfigure else { return nil }
    // Without an advertised analog-audio capability, preserve the existing
    // capture configuration by omitting the audio key entirely.
    guard audioFeatureEnabled(capabilities, "analog_audio_inputs") else {
        return ["receiver_mode": .string(receiverMode)]
    }
    if audioEnabled {
        guard audioInputsAvailable, let device = chosenDevice, audioConfirmed else { return nil }
        return [
            "receiver_mode": .string(receiverMode),
            "audio": .object([
                "device": device["index"],
                "name": device["name"],
                "confirm": .boolean(true),
            ]),
        ]
    }
    return ["receiver_mode": .string(receiverMode), "audio": .null]
}

extension MonitoringWorkspaceModel {
    var analogAudioInputsAvailable: Bool {
        audioFeatureEnabled(capabilities, "analog_audio_inputs")
    }
    var remoteAudioStreamAvailable: Bool {
        audioFeatureEnabled(capabilities, "remote_audio_stream")
    }
    var eventAudioActionsAvailable: Bool {
        audioEvidenceAvailable || remoteAudioStreamAvailable
    }
    var canPlayHonest: Bool {
        canPlay && eventAudioActionsAvailable
    }
    var configurationDirtyHonest: Bool {
        guard analogAudioInputsAvailable else { return false }
        return configurationDirty
    }
    var canSaveConfigurationHonest: Bool {
        guard canConfigure else { return false }
        return honestAudioConfigurationBody(
            capabilities: capabilities,
            receiverMode: receiverMode,
            audioEnabled: audioEnabled,
            chosenDevice: chosenDevice,
            audioInputsAvailable: audioInputs["available"].bool == true,
            audioConfirmed: audioConfirmed,
            canConfigure: true
        ) != nil
    }
    var configurationBodyHonest: [String: MonitoringValue]? {
        honestAudioConfigurationBody(
            capabilities: capabilities,
            receiverMode: receiverMode,
            audioEnabled: audioEnabled,
            chosenDevice: chosenDevice,
            audioInputsAvailable: audioInputs["available"].bool == true,
            audioConfirmed: audioConfirmed,
            canConfigure: canConfigure
        )
    }
}
