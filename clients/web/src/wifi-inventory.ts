/**
 * Separate optional 2.4 / 5 GHz Wi-Fi site inventory helper (Phase 4).
 * Channel-to-frequency mapping matches `radioinspector/wifi.py` (`CHANNEL_FREQUENCIES`).
 * Uncalibrated Wi-Fi adapter RSSI values are strictly isolated and never mixed
 * with Guard spectrum analyzer dBm baselines or thresholds.
 */

export interface WifiChannelMatch {
  channel: number;
  band: '2.4 GHz' | '5 GHz';
  center_hz: number;
  offset_hz: number;
}

export interface WifiInventoryEntry {
  bssid: string;
  ssid: string;
  channel: number;
  frequency_hz: number;
  reported_rssi_dbm: number | null;
  encryption: string;
  authorized: boolean;
  observed_at: string | null;
}

const MAX_WIFI_INVENTORY_ENTRIES = 256;

const WIFI_CHANNELS: ReadonlyMap<number, number> = (() => {
  const map = new Map<number, number>();
  for (let ch = 1; ch <= 13; ch += 1) {
    map.set(ch, 2_407_000_000 + ch * 5_000_000);
  }
  map.set(14, 2_484_000_000);
  for (let ch = 32; ch <= 176; ch += 2) {
    map.set(ch, 5_000_000_000 + ch * 5_000_000);
  }
  map.set(177, 5_885_000_000);
  return map;
})();

export function wifiChannelFrequencyHz(channel: number): number | undefined {
  if (!Number.isSafeInteger(channel)) return undefined;
  return WIFI_CHANNELS.get(channel);
}

export function matchingWifiChannels(
  frequencyHz: number,
  halfWidthHz = 10_000_000,
): WifiChannelMatch[] {
  if (!Number.isFinite(frequencyHz) || frequencyHz <= 0 || halfWidthHz < 0) return [];
  const matches: WifiChannelMatch[] = [];
  for (const [channel, center_hz] of WIFI_CHANNELS) {
    const offset_hz = frequencyHz - center_hz;
    if (Math.abs(offset_hz) <= halfWidthHz) {
      matches.push({
        channel,
        band: channel <= 14 ? '2.4 GHz' : '5 GHz',
        center_hz,
        offset_hz,
      });
    }
  }
  matches.sort((a, b) => Math.abs(a.offset_hz) - Math.abs(b.offset_hz) || a.channel - b.channel);
  return matches;
}

export function normalizeBssid(input: string): string | undefined {
  const trimmed = input.trim().toUpperCase().replace(/-/g, ':');
  return /^[0-9A-F]{2}(:[0-9A-F]{2}){5}$/.test(trimmed) ? trimmed : undefined;
}

export function createWifiInventoryEntry(raw: {
  bssid: string;
  ssid?: string;
  channel: number;
  reported_rssi_dbm?: number | null;
  encryption?: string;
  authorized?: boolean;
  observed_at?: string | null;
}): WifiInventoryEntry {
  const bssid = normalizeBssid(raw.bssid);
  if (!bssid) throw new Error('Invalid Wi-Fi BSSID (expected AA:BB:CC:DD:EE:FF)');
  const frequency_hz = wifiChannelFrequencyHz(raw.channel);
  if (frequency_hz === undefined) throw new Error('Unsupported 2.4/5 GHz Wi-Fi channel');
  let reported_rssi_dbm: number | null = null;
  if (raw.reported_rssi_dbm != null) {
    if (
      typeof raw.reported_rssi_dbm !== 'number' ||
      !Number.isFinite(raw.reported_rssi_dbm) ||
      raw.reported_rssi_dbm < -130 ||
      raw.reported_rssi_dbm > 10
    ) {
      throw new Error('Invalid Wi-Fi RSSI level');
    }
    reported_rssi_dbm = raw.reported_rssi_dbm;
  }
  const ssid = [...String(raw.ssid ?? '').trim()].slice(0, 64).join('');
  const encryption = [...String(raw.encryption ?? '').trim()].slice(0, 40).join('');
  const observed_at =
    typeof raw.observed_at === 'string' && raw.observed_at.trim().length > 0
      ? raw.observed_at.trim().slice(0, 64)
      : null;
  return {
    bssid,
    ssid,
    channel: raw.channel,
    frequency_hz,
    reported_rssi_dbm,
    encryption,
    authorized: raw.authorized === true,
    observed_at,
  };
}

export function parseWifiInventoryImport(jsonText: string): WifiInventoryEntry[] {
  let parsed: unknown;
  try {
    parsed = JSON.parse(jsonText);
  } catch {
    throw new Error('Invalid Wi-Fi inventory JSON');
  }
  let items: unknown[];
  if (Array.isArray(parsed)) {
    items = parsed;
  } else if (
    parsed &&
    typeof parsed === 'object' &&
    (parsed as Record<string, unknown>).schema === 'ori.wifi-inventory.v1' &&
    Array.isArray((parsed as Record<string, unknown>).networks)
  ) {
    items = (parsed as { networks: unknown[] }).networks;
  } else {
    throw new Error('Expected ori.wifi-inventory.v1 or Wi-Fi network array');
  }
  if (items.length > MAX_WIFI_INVENTORY_ENTRIES) {
    throw new Error('Wi-Fi inventory exceeds 256 networks');
  }
  const byBssid = new Map<string, WifiInventoryEntry>();
  for (const item of items) {
    if (!item || typeof item !== 'object') throw new Error('Invalid Wi-Fi network record');
    const row = item as Record<string, unknown>;
    const rssi =
      row.reported_rssi_dbm !== undefined
        ? row.reported_rssi_dbm
        : row.level_dbm !== undefined
          ? row.level_dbm
          : null;
    const entry = createWifiInventoryEntry({
      bssid: typeof row.bssid === 'string' ? row.bssid : '',
      ssid: typeof row.ssid === 'string' ? row.ssid : '',
      channel: typeof row.channel === 'number' ? row.channel : NaN,
      reported_rssi_dbm: rssi as number | null,
      encryption: typeof row.encryption === 'string' ? row.encryption : '',
      authorized: row.authorized === true,
      observed_at: typeof row.observed_at === 'string' ? row.observed_at : null,
    });
    byBssid.set(entry.bssid, entry);
  }
  return [...byBssid.values()];
}

export function buildWifiInventoryExport(
  networks: readonly WifiInventoryEntry[],
  meta?: { project_id?: string; site?: string },
): Record<string, unknown> {
  return {
    schema: 'ori.wifi-inventory.v1',
    exported_at_utc: new Date().toISOString(),
    project_id: meta?.project_id ?? null,
    site: meta?.site ?? null,
    calibration: 'uncalibrated_adapter_rssi',
    guard_dbm_mixed: false,
    networks,
    notice:
      'Separate optional 2.4/5 GHz Wi-Fi inventory. Adapter RSSI values are uncalibrated and are never mixed with Guard spectrum analyzer dBm baselines or thresholds.',
  };
}
