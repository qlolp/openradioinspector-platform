// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it } from 'vitest';
import { Api } from '../src/api';
import { summarizeDecodeCapabilities } from '../src/decode-capabilities';
import { setLocale } from '../src/i18n';
import { SignalIdWorkbench } from '../src/SignalIdWorkbench';
import type { MonitoringEvent } from '../src/types';
import {
  buildWifiInventoryExport,
  matchingWifiChannels,
  normalizeBssid,
  parseWifiInventoryImport,
  wifiChannelFrequencyHz,
} from '../src/wifi-inventory';
import { DecodeCapabilitiesCard, WifiInventoryHelper } from '../src/WifiInventoryHelper';

describe('Phase 4 capability-gated decode and 2.4/5 GHz Wi-Fi inventory', () => {
  it('interprets /capabilities fail-closed and never claims cryptographic decryption', () => {
    expect(summarizeDecodeCapabilities(undefined)).toEqual({
      afEvidenceExport: false,
      verifiedReceiverReadback: false,
      advertisedDigitalStandards: [],
      cryptoDecryptionSupported: false,
    });
    expect(
      summarizeDecodeCapabilities({
        features: {
          audio_evidence_export: true,
          ardv1_rx_readback: true,
          digital_decoder_dmr: true,
          digital_decoder_dstar: 'yes',
          digital_decoder_p25: false,
        },
      }),
    ).toEqual({
      afEvidenceExport: true,
      verifiedReceiverReadback: true,
      advertisedDigitalStandards: ['DMR'],
      cryptoDecryptionSupported: false,
    });
  });

  it('maps 2.4/5 GHz Wi-Fi channels and isolates uncalibrated Wi-Fi RSSI from Guard dBm', () => {
    expect(wifiChannelFrequencyHz(1)).toBe(2_412_000_000);
    expect(wifiChannelFrequencyHz(6)).toBe(2_437_000_000);
    expect(wifiChannelFrequencyHz(36)).toBe(5_180_000_000);
    expect(wifiChannelFrequencyHz(999)).toBeUndefined();

    const hits = matchingWifiChannels(2_437_000_000);
    expect(hits[0]).toMatchObject({ channel: 6, band: '2.4 GHz', offset_hz: 0 });
    expect(hits.map((h) => h.channel)).toEqual(expect.arrayContaining([5, 6, 7]));

    expect(normalizeBssid('aa-bb-cc-11-22-33')).toBe('AA:BB:CC:11:22:33');
    expect(normalizeBssid('invalid')).toBeUndefined();

    const imported = parseWifiInventoryImport(
      JSON.stringify([
        {
          ssid: 'lab-2.4G',
          bssid: '00:11:22:33:44:55',
          channel: 6,
          level_dbm: -51.5,
          encryption: 'WPA2',
          authorized: true,
        },
      ]),
    );
    expect(imported).toHaveLength(1);
    expect(imported[0]).toMatchObject({
      bssid: '00:11:22:33:44:55',
      ssid: 'lab-2.4G',
      channel: 6,
      frequency_hz: 2_437_000_000,
      reported_rssi_dbm: -51.5,
      authorized: true,
    });
    const exported = buildWifiInventoryExport(imported, { project_id: 'p1', site: 'Lab' });
    expect(exported.schema).toBe('ori.wifi-inventory.v1');
    expect(exported.calibration).toBe('uncalibrated_adapter_rssi');
    expect(exported.guard_dbm_mixed).toBe(false);
    expect(parseWifiInventoryImport(JSON.stringify(exported))).toEqual(imported);
  });

  it('renders DecodeCapabilitiesCard, WifiInventoryHelper, and SignalIdWorkbench Wi-Fi channel hints', async () => {
    setLocale('en');
    localStorage.removeItem('ori-wifi-inventory-v1:p-wifi');
    const wifiEvent: MonitoringEvent = {
      id: 'ev-wifi',
      project_id: 'p-wifi',
      kind: 'persistent',
      state: 'open',
      first_seen: '2026-11-11T10:00:00.000000Z',
      last_seen: '2026-11-11T10:00:05.000000Z',
      center_frequency_hz: 2_437_000_000,
      start_frequency_hz: 2_427_000_000,
      end_frequency_hz: 2_447_000_000,
      peak_level: -49.0,
      source_count: 3,
      disposition: 'unreviewed',
      level_unit: 'dBm',
    };
    const api = new Api({
      request: async () => ({
        contract: 'openradioinspector-platform',
        contract_version: 1,
        data: {},
      }),
    });

    const element = document.createElement('div');
    const root = createRoot(element);
    try {
      await act(async () =>
        root.render(
          <div>
            <DecodeCapabilitiesCard
              capabilities={{ features: { audio_evidence_export: true, ardv1_rx_readback: false } }}
            />
            <WifiInventoryHelper projectId="p-wifi" site="Floor 3" />
            <SignalIdWorkbench
              api={api}
              projectId="p-wifi"
              event={wifiEvent}
              busy={false}
              disposition="unreviewed"
              setDisposition={() => {}}
              comment=""
              setComment={() => {}}
              onReview={() => {}}
              decodedVerified={false}
            />
          </div>,
        ),
      );
      expect(element.textContent).toContain('None advertised by node capabilities');
      expect(element.textContent).toContain('Uncalibrated adapter RSSI is never mixed');
      expect(
        element.querySelector('[data-testid="workbench-wifi-channels"]')?.textContent,
      ).toContain('ch 6');

      await act(async () => setLocale('ru'));
      expect(element.textContent).toContain('Возможности разбора содержимого');
      expect(element.textContent).toContain('Не заявлены в capabilities узла');
    } finally {
      localStorage.removeItem('ori-wifi-inventory-v1:p-wifi');
      setLocale('ru');
      await act(async () => root.unmount());
    }
  });
});
