import { useEffect, useState } from 'react';
import { hz, Panel } from './components';
import { summarizeDecodeCapabilities } from './decode-capabilities';
import { t, useLocale } from './i18n';
import type { Capabilities } from './types';
import {
  buildWifiInventoryExport,
  createWifiInventoryEntry,
  parseWifiInventoryImport,
  type WifiInventoryEntry,
} from './wifi-inventory';

export function DecodeCapabilitiesCard({ capabilities }: { capabilities?: Capabilities }) {
  useLocale();
  const summary = summarizeDecodeCapabilities(capabilities);
  return (
    <div data-testid="decode-capabilities-card">
      <Panel title={t('Content analysis capabilities')} eyebrow={t('NODE CAPABILITIES')}>
        <dl className="status-list">
          <div>
            <dt>{t('AF clip and WAV export')}</dt>
            <dd>{summary.afEvidenceExport ? t('Supported') : t('Not advertised by node')}</dd>
          </div>
          <div>
            <dt>{t('Verified receiver readback')}</dt>
            <dd>
              {summary.verifiedReceiverReadback ? t('Supported') : t('Not advertised by node')}
            </dd>
          </div>
          <div>
            <dt>{t('Verified digital IQ decoders')}</dt>
            <dd>
              {summary.advertisedDigitalStandards.length > 0
                ? summary.advertisedDigitalStandards.join(', ')
                : t('None advertised by node capabilities')}
            </dd>
          </div>
        </dl>
        <p className="muted">
          {t(
            'Digital standards appear one by one only after profile and capability verification. Cryptographic decryption is never claimed.',
          )}
        </p>
      </Panel>
    </div>
  );
}

function storageKey(projectId?: string): string {
  return 'ori-wifi-inventory-v1:' + (projectId || 'default');
}

function loadStoredInventory(projectId?: string): WifiInventoryEntry[] {
  try {
    const raw = localStorage.getItem(storageKey(projectId));
    return raw ? parseWifiInventoryImport(raw) : [];
  } catch {
    return [];
  }
}

export function WifiInventoryHelper({ projectId, site }: { projectId?: string; site?: string }) {
  useLocale();
  const [networks, setNetworks] = useState<WifiInventoryEntry[]>(() =>
    loadStoredInventory(projectId),
  );
  const [ssid, setSsid] = useState('');
  const [bssid, setBssid] = useState('');
  const [channel, setChannel] = useState('6');
  const [encryption, setEncryption] = useState('WPA2');
  const [authorized, setAuthorized] = useState(true);
  const [importJson, setImportJson] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    setNetworks(loadStoredInventory(projectId));
    setError('');
  }, [projectId]);

  function persist(next: WifiInventoryEntry[]) {
    setNetworks(next);
    try {
      localStorage.setItem(
        storageKey(projectId),
        JSON.stringify(buildWifiInventoryExport(next, { project_id: projectId, site })),
      );
    } catch {
      // Storage quota errors do not discard in-memory operator session state.
    }
  }

  function addEntry() {
    setError('');
    try {
      const entry = createWifiInventoryEntry({
        bssid,
        ssid,
        channel: Number(channel),
        encryption,
        authorized,
        observed_at: new Date().toISOString(),
      });
      const filtered = networks.filter((item) => item.bssid !== entry.bssid);
      if (filtered.length >= 256) {
        setError('Wi-Fi inventory exceeds 256 networks');
        return;
      }
      persist([...filtered, entry]);
      setSsid('');
      setBssid('');
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure));
    }
  }

  function applyImport() {
    setError('');
    try {
      const imported = parseWifiInventoryImport(importJson);
      persist(imported);
      setImportJson('');
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure));
    }
  }

  function exportJson() {
    const payload = buildWifiInventoryExport(networks, { project_id: projectId, site });
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    try {
      anchor.href = url;
      anchor.download = `ori-wifi-inventory-${projectId || 'site'}.json`;
      anchor.click();
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  const authorizedCount = networks.filter((item) => item.authorized).length;
  const unlistedCount = networks.length - authorizedCount;

  return (
    <details data-testid="wifi-inventory-helper">
      <summary>{t('Optional 2.4 / 5 GHz Wi-Fi inventory')}</summary>
      <p className="callout">
        {t(
          'Separate 2.4 / 5 GHz Wi-Fi inventory. Uncalibrated adapter RSSI is never mixed with Guard spectrum analyzer dBm.',
        )}
      </p>
      <p className="muted">
        {t('Recorded APs')}: {networks.length} · {t('authorized')}: {authorizedCount} ·{' '}
        {t('unverified APs')}: {unlistedCount}
      </p>
      <div className="form-grid">
        <label>
          SSID
          <input maxLength={64} value={ssid} onChange={(e) => setSsid(e.target.value)} />
        </label>
        <label>
          BSSID
          <input
            placeholder="AA:BB:CC:DD:EE:FF"
            value={bssid}
            onChange={(e) => setBssid(e.target.value)}
          />
        </label>
        <label>
          {t('Wi-Fi channel')}
          <input
            type="number"
            min={1}
            max={177}
            value={channel}
            onChange={(e) => setChannel(e.target.value)}
          />
        </label>
        <label>
          {t('Security')}
          <input
            maxLength={40}
            value={encryption}
            onChange={(e) => setEncryption(e.target.value)}
          />
        </label>
      </div>
      <label className="check">
        <input
          type="checkbox"
          checked={authorized}
          onChange={(e) => setAuthorized(e.target.checked)}
        />
        {t('Authorized site access point')}
      </label>
      <div className="actions">
        <button type="button" disabled={!bssid.trim()} onClick={addEntry}>
          {t('Add Wi-Fi access point')}
        </button>
        <button type="button" disabled={networks.length === 0} onClick={exportJson}>
          {t('Export Wi-Fi inventory JSON')}
        </button>
      </div>
      {networks.length > 0 && (
        <ul className="check-list">
          {networks.map((item) => (
            <li key={item.bssid}>
              <strong className="mono">{item.ssid || t('Hidden SSID')}</strong> ·{' '}
              <span className="mono">{item.bssid}</span> · ch {item.channel} (
              {hz(item.frequency_hz)})
              {item.reported_rssi_dbm != null && (
                <>
                  {' · '}
                  <span className="mono">RSSI {item.reported_rssi_dbm} dBm (uncalibrated)</span>
                </>
              )}
              {' · '}
              <span>{item.authorized ? t('authorized') : t('unreviewed')}</span>
            </li>
          ))}
        </ul>
      )}
      <label>
        {t('Import Wi-Fi snapshot JSON')}
        <textarea rows={2} value={importJson} onChange={(e) => setImportJson(e.target.value)} />
      </label>
      <div className="actions">
        <button type="button" disabled={!importJson.trim()} onClick={applyImport}>
          {t('Import Wi-Fi JSON')}
        </button>
      </div>
      {error && (
        <p role="alert" className="error-text">
          {t(error)}
        </p>
      )}
    </details>
  );
}
