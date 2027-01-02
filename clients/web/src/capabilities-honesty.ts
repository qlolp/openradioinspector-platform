import type { Capabilities } from './types';

/** True only when the core advertises an explicit boolean capability. */
export function featureEnabled(
  features: Record<string, unknown> | undefined,
  name: string,
): boolean {
  return features?.[name] === true;
}

export function analogAudioInputsAvailable(capabilities?: Capabilities): boolean {
  return featureEnabled(capabilities?.features, 'analog_audio_inputs');
}

export function audioEvidenceAvailable(capabilities?: Capabilities): boolean {
  return featureEnabled(capabilities?.features, 'audio_evidence_export');
}

export function remoteAudioStreamAvailable(capabilities?: Capabilities): boolean {
  return featureEnabled(capabilities?.features, 'remote_audio_stream');
}

/** Event playback/export is honest only when the core advertises archive audio. */
export function eventAudioActionsAvailable(capabilities?: Capabilities): boolean {
  return audioEvidenceAvailable(capabilities) || remoteAudioStreamAvailable(capabilities);
}

const HONESTY_LABELS: Record<string, string> = {
  audio_capture_and_live_stream: 'Live host audio capture',
  host_audio_capture: 'Host audio capture on this node',
  legacy_panorama_workspace: 'Legacy panorama workspace',
  guard_orchestration: 'Guard orchestration',
  instrument_workers: 'Instrument workers',
  research_http: 'Research HTTP methods',
  tasks: 'Task scheduler',
  advanced_analysis: 'Advanced analysis',
  archive_export: 'Archive export',
};

export function unsupportedFeatureLabels(capabilities?: Capabilities): string[] {
  const raw = capabilities?.candidate?.unsupported_features;
  if (!Array.isArray(raw)) return [];
  const labels: string[] = [];
  for (const item of raw) {
    if (typeof item !== 'string' || !item) continue;
    labels.push(HONESTY_LABELS[item] ?? item.replaceAll('_', ' '));
  }
  return labels;
}

export function hardwareValidationLabel(capabilities?: Capabilities): string | undefined {
  const value = capabilities?.candidate?.hardware_validation;
  return typeof value === 'string' && value ? value : undefined;
}
