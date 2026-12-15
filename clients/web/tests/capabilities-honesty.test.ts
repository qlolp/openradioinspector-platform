import { expect, it } from 'vitest';
import {
  analogAudioInputsAvailable,
  eventAudioActionsAvailable,
  featureEnabled,
  hardwareValidationLabel,
  unsupportedFeatureLabels,
} from '../src/capabilities-honesty';
import type { Capabilities } from '../src/types';

it('requires explicit true for capability gates', () => {
  expect(featureEnabled({ analog_audio_inputs: true }, 'analog_audio_inputs')).toBe(true);
  expect(featureEnabled({ analog_audio_inputs: false }, 'analog_audio_inputs')).toBe(false);
  expect(featureEnabled({}, 'analog_audio_inputs')).toBe(false);
  expect(analogAudioInputsAvailable({ features: {} })).toBe(false);
});

it('allows event audio only when export or remote stream is advertised', () => {
  const none: Capabilities = { features: {} };
  const exportOnly: Capabilities = { features: { audio_evidence_export: true } };
  const streamOnly: Capabilities = { features: { remote_audio_stream: true } };
  expect(eventAudioActionsAvailable(none)).toBe(false);
  expect(eventAudioActionsAvailable(exportOnly)).toBe(true);
  expect(eventAudioActionsAvailable(streamOnly)).toBe(true);
});

it('maps unsupported feature codes for honesty copy', () => {
  const capabilities: Capabilities = {
    features: {},
    candidate: {
      hardware_validation: 'not_run',
      unsupported_features: ['host_audio_capture', 'tasks', 'mystery_feature'],
    },
  };
  expect(hardwareValidationLabel(capabilities)).toBe('not_run');
  expect(unsupportedFeatureLabels(capabilities)).toEqual([
    'Host audio capture on this node',
    'Task scheduler',
    'mystery feature',
  ]);
});
