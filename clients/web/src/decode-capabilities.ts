import type { Capabilities } from './types';

export interface DecodeCapabilitySummary {
  afEvidenceExport: boolean;
  verifiedReceiverReadback: boolean;
  advertisedDigitalStandards: string[];
  cryptoDecryptionSupported: false;
}

const DIGITAL_DECODER_PREFIX = 'digital_decoder_';

/**
 * Fail-closed Phase 4 capability interpreter over `/api/v1/capabilities`.
 * Only standards explicitly reported as boolean `true` by the core are listed.
 * Cryptographic traffic decryption is never claimed.
 */
export function summarizeDecodeCapabilities(
  capabilities?: Pick<Capabilities, 'features'> | null,
): DecodeCapabilitySummary {
  const features = capabilities?.features ?? {};
  const standards: string[] = [];
  for (const [key, value] of Object.entries(features)) {
    if (key.startsWith(DIGITAL_DECODER_PREFIX) && value === true) {
      const name = key.slice(DIGITAL_DECODER_PREFIX.length).trim();
      if (name.length > 0 && name.length <= 32 && /^[a-z0-9_-]+$/i.test(name)) {
        standards.push(name.toUpperCase());
      }
    }
  }
  standards.sort();
  return {
    afEvidenceExport: features.audio_evidence_export === true,
    verifiedReceiverReadback: features.ardv1_rx_readback === true,
    advertisedDigitalStandards: standards,
    cryptoDecryptionSupported: false,
  };
}
