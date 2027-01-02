import { useEffect, useMemo, useState } from 'react';
import { ZS407_RECEIVE } from './api';
import { Spectrum, Waterfall } from './charts';
import { Modal, hz, titleCase, utc } from './components';
import { localNumber, t } from './i18n';
import { decimate, prepareSweep } from './pipeline';
import { useArchiveRead } from './RfExplorerOriginals';
import type { FrequencyRange } from './spectrum-view';
import type { DisplaySweep, Session, Sweep, WorkerStatus } from './types';
import { type Desk, message } from './useDesk';
import { encodePathSegment } from './wire';
import {
  extractZs407GuardStatus,
  isZs407GuardSession,
  isZs407Session,
  makeZs407ReferenceId,
  zs407GuardSession,
  zs407Session,
  type Zs407GuardForm,
  type Zs407RuleKind,
  type Zs407SiteRule,
} from './zs407';
import { Zs407DetailHint, Zs407DetailPanel, zs407KindLabel } from './Zs407Detail';
import { zs407DetailEligible } from './zs407-detail';
import { useZs407Watch, type Zs407Watch } from './useZs407Watch';
import { zs407Pending, zs407PrioritySupported, zs407Scope } from './zs407-guard';
import {
  Zs407GuardJournal,
  Zs407GuardLive,
  Zs407PriorityField,
  zs407Notice,
  zs407PendingText,
} from './Zs407Guard';

export function Zs407Receive({ desk }: { desk: Desk }) {
  const [open, setOpen] = useState(false);
  const [freshId, setFreshId] = useState<string>();
  const features = desk.capabilities?.features;
  const supported =
    features?.explicit_serial_adapters === true && features.tinysa_zs407_receive === true;
  const sessions = desk.sessions.filter(isZs407Session);
  const running = sessions.find((s) => s.state === 'running');
  const guarded = sessions.find((s) => s.state === 'running' && isZs407GuardSession(s));
  const watch = useZs407Watch(desk.api, supported ? guarded : undefined, freshId, zs407Notice);
  if (!supported) return null;
  const pending = watch.episodes.filter(zs407Pending).length;
  return (
    <>
      <button
        type="button"
        aria-haspopup="dialog"
        disabled={desk.busy || !desk.connected}
        onClick={() => setOpen(true)}
      >
        {running ? t('ZS407 · open session') : t('ZS407 receive')}
        {pending > 0 && ` · ${zs407PendingText(pending)}`}
      </button>
      {open && (
        <ReceiveDialog
          desk={desk}
          sessions={sessions}
          initial={running?.id ?? (pending > 0 ? watch.sessionId : undefined) ?? ''}
          watch={watch}
          onStarted={setFreshId}
          close={() => setOpen(false)}
        />
      )}
    </>
  );
}

function ReceiveDialog({
  desk,
  sessions,
  initial,
  watch,
  onStarted,
  close,
}: {
  desk: Desk;
  sessions: Session[];
  initial: string;
  watch: Zs407Watch;
  onStarted: (id: string) => void;
  close: () => void;
}) {
  const guardSupported =
    desk.capabilities?.features.tinysa_zs407_guard === true ||
    desk.capabilities?.features.tinysa_zs407_monitor === true;
  const [wizardMode, setWizardMode] = useState<'single' | 'guard'>('single');
  const [choice, choose] = useState(initial);
  const [created, setCreated] = useState<Session>();
  const [revision, setRevision] = useState(0);
  const [form, setForm] = useState({
    name: 'tinySA ULTRA+ ZS407',
    analyzerPort: '',
    startHz: 88000000,
    stopHz: 108000000,
    points: 201,
    rbwHz: 30000,
  });
  const [guardForm, setGuardForm] = useState<Zs407GuardForm>(() => ({
    name: 'ZS407 Guard · FM',
    analyzerPort: '',
    startHz: 88_000_000,
    stopHz: 108_000_000,
    stepHz: 100_000,
    rbwHz: 30_000,
    ultra: false,
    learn: 4,
    marginDb: 15,
    siteEnabled: desk.capabilities?.features.tinysa_zs407_monitor === true,
    siteName: 'Кабинет',
    reference: makeZs407ReferenceId(),
    reuse: false,
    rules: [],
  }));
  const [ruleDraft, setRuleDraft] = useState<{
    name: string;
    kind: Zs407RuleKind;
    startMhz: string;
    stopMhz: string;
    limitDbm: string;
  }>({
    name: 'Контроль FM',
    kind: 'limit',
    startMhz: '88',
    stopMhz: '108',
    limitDbm: '-55',
  });

  const ports = useArchiveRead<{ ports: string[] }>(
    desk.api,
    !choice && desk.capabilities?.features.serial_port_candidates === true
      ? '/serial-ports'
      : undefined,
  );
  const available =
    created && !sessions.some((s) => s.id === created.id) ? [created, ...sessions] : sessions;
  const session = available.find((s) => s.id === choice);
  const priorSiteVisits = useMemo(() => {
    const out: { sessionId: string; site: string; reference: string; bandText: string }[] = [];
    const seen = new Set<string>();
    for (const s of available) {
      const st = s.streams[0]?.settings as Record<string, unknown> | undefined;
      const mon = st?.zs407_monitor as { site?: string; reference?: string } | undefined;
      const surv = st?.zs407_survey as { start_hz?: number; stop_hz?: number } | undefined;
      if (mon?.reference && mon.site && !seen.has(mon.reference)) {
        seen.add(mon.reference);
        out.push({
          sessionId: s.id,
          site: mon.site,
          reference: mon.reference,
          bandText:
            surv?.start_hz && surv?.stop_hz ? `${hz(surv.start_hz)}–${hz(surv.stop_hz)}` : s.name,
        });
      }
    }
    return out;
  }, [available]);

  const blocked = desk.busy || !desk.connected;
  const graceful = desk.capabilities?.features.graceful_device_stop === true;
  const guardRequest =
    guardForm.siteEnabled && zs407PrioritySupported(guardForm)
      ? guardForm
      : { ...guardForm, priorityHz: undefined };
  let problem = '';
  try {
    if (wizardMode === 'single') zs407Session(form);
    else zs407GuardSession(guardRequest);
  } catch (e) {
    problem = message(e);
  }

  async function refresh() {
    setRevision((n) => n + 1);
    await desk.reloadSessions();
  }

  async function start() {
    if (blocked || choice || !graceful) return;
    await desk.run(
      wizardMode === 'guard' ? 'Start ZS407 Guard' : 'Start ZS407 reception',
      async () => {
        const request =
          wizardMode === 'guard' ? zs407GuardSession(guardRequest) : zs407Session(form);
        try {
          const saved = await desk.api.post<Session>('/sessions', request);
          const source = request.streams[0],
            actual = saved.streams[0];
          const settingsMatch =
            wizardMode === 'guard'
              ? isZs407GuardSession(saved) &&
                zs407Scope(saved).priorityHz === guardRequest.priorityHz
              : ['start_hz', 'stop_hz', 'points', 'rbw_hz'].every(
                  (k) => actual.settings[k] === (source.settings as Record<string, unknown>)[k],
                );
          if (
            !isZs407Session(saved) ||
            saved.state !== 'draft' ||
            actual.port !== source.port ||
            !settingsMatch
          )
            throw Error('Source evidence mismatch');
          onStarted(saved.id);
          setCreated(saved);
          choose(saved.id);
          const path = '/sessions/' + encodePathSegment(saved.id);
          await desk.api.post(path + '/start');
          setCreated({ ...saved, state: 'running' });
          await desk.api.post(path + '/streams/' + encodePathSegment(actual.id) + '/start');
        } finally {
          await refresh();
        }
      },
      [],
    );
  }

  async function stop() {
    if (blocked || !session || session.state !== 'running' || !graceful) return;
    await desk.run(
      'Stop ZS407 reception',
      async () => {
        const path = '/sessions/' + encodePathSegment(session.id);
        try {
          const result = await desk.api.post<WorkerStatus>(
            path + '/streams/' + encodePathSegment(session.streams[0].id) + '/stop',
            { mode: 'graceful' },
          );
          if (
            result.session_id !== session.id ||
            result.stream_id !== session.streams[0].id ||
            result.alive !== false
          )
            throw Error('Wait for the core to confirm that the stream has stopped.');
          await desk.api.post(path + '/stop');
          setCreated({ ...session, state: 'stopped' });
        } finally {
          await refresh();
        }
      },
      [],
    );
  }

  const applyGuardPreset = (preset: 'fm' | 'full' | 'uhf') => {
    if (preset === 'fm') {
      setGuardForm((p) => ({
        ...p,
        name: 'ZS407 Guard · FM 88–108 MHz',
        startHz: 88_000_000,
        stopHz: 108_000_000,
        stepHz: 100_000,
        rbwHz: 30_000,
        ultra: false,
        learn: 4,
      }));
    } else if (preset === 'uhf') {
      setGuardForm((p) => ({
        ...p,
        name: 'ZS407 Guard · UHF 400–500 MHz',
        startHz: 400_000_000,
        stopHz: 500_000_000,
        stepHz: 100_000,
        rbwHz: 30_000,
        ultra: false,
        learn: 6,
      }));
    } else {
      setGuardForm((p) => ({
        ...p,
        name: 'ZS407 Guard · Full 0.1–6000 MHz',
        startHz: 100_000,
        stopHz: 6_000_000_000,
        stepHz: 599_990,
        rbwHz: 850_000,
        ultra: true,
        learn: 12,
      }));
    }
  };

  const addRule = () => {
    const start_hz = Math.round(Number(ruleDraft.startMhz) * 1_000_000);
    const stop_hz = Math.round(Number(ruleDraft.stopMhz) * 1_000_000);
    const limit_dbm = Number(ruleDraft.limitDbm);
    if (!ruleDraft.name.trim() || !Number.isFinite(start_hz) || !Number.isFinite(stop_hz)) return;
    const rule: Zs407SiteRule = {
      name: ruleDraft.name.trim(),
      kind: ruleDraft.kind,
      start_hz,
      stop_hz,
      limit_dbm: Number.isFinite(limit_dbm) ? limit_dbm : -60,
    };
    setGuardForm((p) => ({ ...p, rules: [...p.rules, rule] }));
  };

  return (
    <Modal
      label={t('ZS407 receive')}
      wide
      close={() => {
        if (!desk.busy) close();
      }}
    >
      <h2>tinySA ULTRA+ ZS407</h2>
      {guardSupported ? (
        <div className="workbench-tabs" role="tablist" aria-label={t('ZS407 operating mode')}>
          <button
            type="button"
            aria-pressed={wizardMode === 'single'}
            onClick={() => setWizardMode('single')}
          >
            {t('Single window (100 kHz–800 MHz)')}
          </button>
          <button
            type="button"
            aria-pressed={wizardMode === 'guard'}
            onClick={() => setWizardMode('guard')}
          >
            {t('Spectrum Guard Wizard (up to 6 GHz)')}
          </button>
        </div>
      ) : (
        <p className="muted">
          {t(
            'Single-window reception only. No scan plans, guard or manual control. Closing this window leaves reception running.',
          )}
        </p>
      )}
      <label>
        {t('Receive session')}
        <select value={choice} disabled={blocked} onChange={(e) => choose(e.target.value)}>
          <option value="">{t('New ZS407 session')}</option>
          {available.map((s) => (
            <option key={s.id} value={s.id}>
              {s.name} · {s.streams[0].port} · {titleCase(s.state)} · {s.id}
            </option>
          ))}
        </select>
      </label>
      {session ? (
        <>
          <Readings key={session.id + '/' + revision} desk={desk} session={session} watch={watch} />
          {session.state === 'running' && (
            <button type="button" disabled={blocked || !graceful} onClick={() => void stop()}>
              {t('Stop ZS407 reception')}
            </button>
          )}
        </>
      ) : (
        !choice &&
        (wizardMode === 'single' ? (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void start();
            }}
          >
            <div className="form-grid">
              <label>
                {t('Session name')}
                <input
                  required
                  maxLength={200}
                  value={form.name}
                  onChange={(e) => setForm({ ...form, name: e.target.value })}
                />
              </label>
              <label>
                {t('tinySA serial port')}
                <input
                  required
                  list="zs407-ports"
                  placeholder={t('/dev/ttyACM0 or COM3')}
                  value={form.analyzerPort}
                  onChange={(e) => setForm({ ...form, analyzerPort: e.target.value })}
                />
              </label>
              <datalist id="zs407-ports">
                {ports?.value?.ports.map((port) => (
                  <option key={port} value={port} />
                ))}
              </datalist>
              {(['startHz', 'stopHz', 'points'] as const).map((k) => (
                <label key={k}>
                  {t(
                    k === 'points'
                      ? 'Points'
                      : k === 'startHz'
                        ? 'Start frequency (Hz)'
                        : 'Stop frequency (Hz)',
                  )}
                  <input
                    type="number"
                    min={k === 'points' ? 2 : 100000}
                    max={k === 'points' ? 290 : 800000000}
                    step="1"
                    required
                    value={form[k] || ''}
                    onChange={(e) => setForm({ ...form, [k]: Number(e.target.value) })}
                  />
                </label>
              ))}
              <label>
                {t('Requested RBW')}
                <select
                  value={form.rbwHz}
                  onChange={(e) => setForm({ ...form, rbwHz: Number(e.target.value) })}
                >
                  <option value={10000}>{t('10 kHz')}</option>
                  <option value={30000}>{t('30 kHz')}</option>
                </select>
              </label>
            </div>
            <p>
              {t(
                'The core checks the model and firmware before setup. Use 100 kHz–800 MHz and 2–290 points.',
              )}
            </p>
            {form.analyzerPort && problem && (
              <p className="error-text" role="alert">
                {t(problem)}
              </p>
            )}
            <button type="submit" className="primary" disabled={blocked || !!problem || !graceful}>
              {t('Start ZS407 reception')}
            </button>
          </form>
        ) : (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void start();
            }}
          >
            <div className="actions">
              <span className="muted">{t('Quick presets')}:</span>
              <button type="button" onClick={() => applyGuardPreset('fm')}>
                {t('Fast FM check (88–108 MHz)')}
              </button>
              <button type="button" onClick={() => applyGuardPreset('uhf')}>
                {t('UHF 400–500 MHz')}
              </button>
              <button type="button" onClick={() => applyGuardPreset('full')}>
                {t('Full band 0.1–6000 MHz (Ultra)')}
              </button>
            </div>
            <div className="form-grid">
              <label>
                {t('Session name')}
                <input
                  required
                  maxLength={200}
                  value={guardForm.name}
                  onChange={(e) => setGuardForm({ ...guardForm, name: e.target.value })}
                />
              </label>
              <label>
                {t('tinySA serial port')}
                <input
                  required
                  list="zs407-ports"
                  placeholder={t('/dev/cu.usbmodem… or COM3')}
                  value={guardForm.analyzerPort}
                  onChange={(e) => setGuardForm({ ...guardForm, analyzerPort: e.target.value })}
                />
              </label>
              <datalist id="zs407-ports">
                {ports?.value?.ports.map((port) => (
                  <option key={port} value={port} />
                ))}
              </datalist>
              <label>
                {t('Start frequency (Hz)')}
                <input
                  type="number"
                  min={100000}
                  max={5999900000}
                  required
                  value={guardForm.startHz}
                  onChange={(e) => setGuardForm({ ...guardForm, startHz: Number(e.target.value) })}
                />
              </label>
              <label>
                {t('Stop frequency (Hz)')}
                <input
                  type="number"
                  min={200000}
                  max={6000000000}
                  required
                  value={guardForm.stopHz}
                  onChange={(e) => {
                    const stopHz = Number(e.target.value);
                    setGuardForm({
                      ...guardForm,
                      stopHz,
                      ultra: stopHz > 800_000_000 ? true : guardForm.ultra,
                    });
                  }}
                />
              </label>
              <label>
                {t('Grid step (Hz)')}
                <input
                  type="number"
                  min={10000}
                  max={5000000}
                  required
                  value={guardForm.stepHz}
                  onChange={(e) => setGuardForm({ ...guardForm, stepHz: Number(e.target.value) })}
                />
              </label>
              <label>
                {t('Requested RBW')}
                <select
                  value={guardForm.rbwHz}
                  onChange={(e) => setGuardForm({ ...guardForm, rbwHz: Number(e.target.value) })}
                >
                  <option value={10000}>10 kHz</option>
                  <option value={30000}>30 kHz</option>
                  <option value={100000}>100 kHz</option>
                  <option value={300000}>300 kHz</option>
                  <option value={850000}>850 kHz</option>
                </select>
              </label>
              <label>
                {t('Learning passes (4–30)')}
                <input
                  type="number"
                  min={4}
                  max={170}
                  value={guardForm.learn}
                  onChange={(e) => setGuardForm({ ...guardForm, learn: Number(e.target.value) })}
                />
              </label>
              <label>
                {t('Alert margin (dB)')}
                <input
                  type="number"
                  min={3}
                  max={30}
                  value={guardForm.marginDb}
                  onChange={(e) => setGuardForm({ ...guardForm, marginDb: Number(e.target.value) })}
                />
              </label>
            </div>
            <label className="checkbox-row">
              <input
                type="checkbox"
                checked={guardForm.ultra}
                onChange={(e) => setGuardForm({ ...guardForm, ultra: e.target.checked })}
              />
              {t('Enable Ultra harmonic mode (required above 800 MHz)')}
            </label>
            {desk.capabilities?.features.tinysa_zs407_monitor === true && (
              <div className="zs407-site-box">
                <label className="checkbox-row">
                  <input
                    type="checkbox"
                    checked={guardForm.siteEnabled}
                    onChange={(e) => setGuardForm({ ...guardForm, siteEnabled: e.target.checked })}
                  />
                  {t('Enable site profile, background reuse & custom rules')}
                </label>
                {guardForm.siteEnabled && (
                  <>
                    <div className="form-grid">
                      <label>
                        {t('Site / room name')}
                        <input
                          maxLength={64}
                          value={guardForm.siteName}
                          onChange={(e) => setGuardForm({ ...guardForm, siteName: e.target.value })}
                        />
                      </label>
                      <label>
                        {t('Visit mode')}
                        <select
                          value={guardForm.reuse ? 'revisit' : 'new'}
                          onChange={(e) => {
                            const reuse = e.target.value === 'revisit';
                            setGuardForm({
                              ...guardForm,
                              reuse,
                              reference:
                                reuse && priorSiteVisits[0]
                                  ? priorSiteVisits[0].reference
                                  : makeZs407ReferenceId(),
                            });
                          }}
                        >
                          <option value="new">{t('New background training')}</option>
                          <option value="revisit">
                            {t('Revisit site (3-pass check against saved baseline)')}
                          </option>
                        </select>
                      </label>
                      {guardForm.reuse && priorSiteVisits.length > 0 && (
                        <label>
                          {t('Saved site baseline')}
                          <select
                            value={guardForm.reference}
                            onChange={(e) => {
                              const picked = priorSiteVisits.find(
                                (v) => v.reference === e.target.value,
                              );
                              setGuardForm({
                                ...guardForm,
                                reference: e.target.value,
                                siteName: picked?.site ?? guardForm.siteName,
                              });
                            }}
                          >
                            {priorSiteVisits.map((v) => (
                              <option key={v.reference} value={v.reference}>
                                {v.site} · {v.bandText} ({v.reference.slice(0, 8)})
                              </option>
                            ))}
                          </select>
                        </label>
                      )}
                    </div>
                    <details>
                      <summary>
                        {t('Site rules')} ({guardForm.rules.length})
                      </summary>
                      <div className="form-grid">
                        <label>
                          {t('Rule name')}
                          <input
                            value={ruleDraft.name}
                            onChange={(e) => setRuleDraft({ ...ruleDraft, name: e.target.value })}
                          />
                        </label>
                        <label>
                          {t('Action')}
                          <select
                            value={ruleDraft.kind}
                            onChange={(e) =>
                              setRuleDraft({ ...ruleDraft, kind: e.target.value as Zs407RuleKind })
                            }
                          >
                            <option value="immediate">{t('Limit · immediate')}</option>
                            <option value="limit">{t('Limit · 3 of 4 passes')}</option>
                            <option value="watch">{t('Watch changes')}</option>
                            <option value="allowed">{t('Known signal')}</option>
                          </select>
                        </label>
                        <label>
                          {t('From (MHz)')}
                          <input
                            type="number"
                            step="0.01"
                            value={ruleDraft.startMhz}
                            onChange={(e) =>
                              setRuleDraft({ ...ruleDraft, startMhz: e.target.value })
                            }
                          />
                        </label>
                        <label>
                          {t('To (MHz)')}
                          <input
                            type="number"
                            step="0.01"
                            value={ruleDraft.stopMhz}
                            onChange={(e) =>
                              setRuleDraft({ ...ruleDraft, stopMhz: e.target.value })
                            }
                          />
                        </label>
                        <label>
                          {t('Limit (dBm)')}
                          <input
                            type="number"
                            min={-160}
                            max={0}
                            value={ruleDraft.limitDbm}
                            onChange={(e) =>
                              setRuleDraft({ ...ruleDraft, limitDbm: e.target.value })
                            }
                          />
                        </label>
                      </div>
                      <button type="button" onClick={addRule}>
                        + {t('Add rule')}
                      </button>
                      {guardForm.rules.length > 0 && (
                        <ul>
                          {guardForm.rules.map((r, idx) => (
                            <li key={`${r.name}-${idx}`} className="mono">
                              {r.name} ({r.kind}): {hz(r.start_hz)}–{hz(r.stop_hz)} @ {r.limit_dbm}{' '}
                              dBm{' '}
                              <button
                                type="button"
                                onClick={() =>
                                  setGuardForm((p) => ({
                                    ...p,
                                    rules: p.rules.filter((_, j) => j !== idx),
                                  }))
                                }
                              >
                                ×
                              </button>
                            </li>
                          ))}
                        </ul>
                      )}
                    </details>
                  </>
                )}
              </div>
            )}
            {guardForm.siteEnabled && desk.capabilities?.features.tinysa_zs407_monitor === true && (
              <Zs407PriorityField
                form={guardForm}
                onChange={(priorityHz) => setGuardForm((p) => ({ ...p, priorityHz }))}
              />
            )}
            {desk.capabilities?.features.tinysa_zs407_detail === true &&
              zs407DetailEligible(guardForm) && <Zs407DetailHint />}
            {guardForm.analyzerPort && problem && (
              <p className="error-text" role="alert">
                {t(problem)}
              </p>
            )}
            <button type="submit" className="primary" disabled={blocked || !!problem || !graceful}>
              {guardForm.reuse ? t('Check site baseline & arm') : t('Start training & guard')}
            </button>
          </form>
        ))
      )}
      {!graceful && <p role="alert">{t('This core does not support graceful stop.')}</p>}
      {desk.action.state === 'Error' && (
        <p role="alert" className="error-text">
          {t(desk.action.text)}
        </p>
      )}
      <div className="actions">
        <button
          type="button"
          disabled={blocked}
          onClick={() => void desk.run('Refresh sessions', refresh, [])}
        >
          {t('Refresh sessions')}
        </button>
        <button type="button" disabled={desk.busy} onClick={close}>
          {t('Close')}
        </button>
      </div>
    </Modal>
  );
}

// Worker counters reset on core restart. Follow one archive snapshot for a stopped stream.
function useArchivedCount(api: Desk['api'], sessionId: string, streamId: string, enabled: boolean) {
  const [count, setCount] = useState<number>();
  useEffect(() => {
    setCount(undefined);
    if (!enabled) return;
    const controller = new AbortController();
    const { signal } = controller;
    async function read() {
      const path = '/sessions/' + encodePathSegment(sessionId) + '/sweep-summaries?';
      const query = new URLSearchParams({ stream_id: streamId, limit: '100' });
      const seen = new Set<string>();
      let total = 0;
      while (!signal.aborted) {
        const { items, next_cursor: next } = await api.get<{
          items: Pick<Sweep, 'stream_id' | 'session_id'>[];
          next_cursor: string | null;
        }>(path + query, signal);
        if (
          signal.aborted ||
          !Array.isArray(items) ||
          items.length > 100 ||
          items.some((row) => row.session_id !== sessionId || row.stream_id !== streamId)
        )
          return;
        total += items.length;
        if (next === null) {
          setCount(total);
          return;
        }
        if (!items.length || typeof next !== 'string' || !next || seen.has(next)) return;
        seen.add(next);
        query.set('after', next);
      }
    }
    // An unavailable count must not hide the archived spectrum or present a partial total.
    void read().catch(() => {
      if (!signal.aborted) setCount(undefined);
    });
    return () => controller.abort();
  }, [api, sessionId, streamId, enabled]);
  return count;
}

function Readings({ desk, session, watch }: { desk: Desk; session: Session; watch: Zs407Watch }) {
  const stream = session.streams[0];
  const isGuard = isZs407GuardSession(session);
  const path = '/sessions/' + encodePathSegment(session.id);
  const poll = session.state === 'running' ? 1500 : 0;
  const statuses = useArchiveRead<WorkerStatus[]>(desk.api, path + '/workers', poll);
  const data = useArchiveRead<Sweep[]>(
    desk.api,
    path + '/sweeps?' + new URLSearchParams({ stream_id: stream.id, limit: isGuard ? '24' : '1' }),
    poll,
  );
  const [viewRange, setViewRange] = useState<FrequencyRange | undefined>(undefined);
  const [hoverHz, setHoverHz] = useState<number | null>(null);
  const worker = statuses?.error
    ? undefined
    : statuses?.value?.find((w) => w.stream_id === stream.id && w.session_id === session.id);
  const archivedCount = useArchivedCount(
    desk.api,
    session.id,
    stream.id,
    session.state !== 'running',
  );
  const sweepCount = session.state === 'running' ? worker?.measurements : archivedCount;
  const sweeps = data?.value ?? [];
  // The archive returns the latest sweeps in chronological order.
  const source = sweeps.at(-1);
  const trusted = (s: Sweep) =>
    s.session_id === session.id &&
    s.stream_id === stream.id &&
    s.level_unit === 'dBm' &&
    s.settings?.receive_profile === ZS407_RECEIVE &&
    s.settings.adapter === 'tinysa-serial' &&
    s.settings.simulated === false;
  let plot: DisplaySweep | undefined,
    error = statuses?.error || data?.error || worker?.last_error;
  if (source && !data?.error) {
    try {
      if (!trusted(source)) throw Error('Source evidence mismatch');
      plot = decimate(source);
    } catch (e) {
      error = message(e);
    }
  }
  const waterfallRows = useMemo(() => {
    if (!isGuard || sweeps.length < 2) return [];
    const rows: DisplaySweep[] = [];
    for (const s of sweeps) {
      const prepared = prepareSweep(s);
      if (prepared.sweep) rows.push(prepared.sweep);
    }
    return rows;
  }, [isGuard, sweeps]);

  const verified = useMemo(
    () => (isGuard && source && trusted(source) ? sweeps.filter(trusted) : []),
    [isGuard, sweeps, source],
  );
  const guardStatus = useMemo(
    () => (isGuard ? extractZs407GuardStatus(source, session, verified.slice(0, -1)) : null),
    [isGuard, source, session, verified],
  );
  const survey = stream.settings.zs407_survey as
    { start_hz?: number; stop_hz?: number } | undefined;
  const lowHz = Number(survey?.start_hz ?? stream.settings.start_hz);
  const highHz = Number(survey?.stop_hz ?? stream.settings.stop_hz);

  return (
    <>
      <p>
        {stream.port} · {hz(lowHz)} – {hz(highHz)} ·{' '}
        {worker
          ? titleCase(worker.state)
          : session.state === 'running'
            ? t('Not reported by the core')
            : titleCase(session.state)}{' '}
        · {t('Sweeps')} {sweepCount ?? '—'}
      </p>
      {guardStatus && (
        <div className="zs407-guard-hud" data-testid="zs407-guard-hud">
          <span
            className={
              'badge ' +
              (guardStatus.phase === 'armed'
                ? 'good'
                : guardStatus.phase === 'checking'
                  ? 'warn'
                  : '')
            }
          >
            {guardStatus.phase === 'armed'
              ? t('GUARD ARMED')
              : guardStatus.phase === 'checking'
                ? `${t('Checking baseline')} ${guardStatus.completed}/${guardStatus.required}`
                : `${t('Learning background')} ${guardStatus.completed}/${guardStatus.required}`}
          </span>
          {guardStatus.pass != null && (
            <span className="mono muted">
              {t('Pass')} #{guardStatus.pass}
              {guardStatus.windowTotal && guardStatus.windowTotal > 1
                ? ` · ${t('Window')} ${(guardStatus.windowIndex ?? 0) + 1}/${guardStatus.windowTotal}`
                : ''}
            </span>
          )}
          {guardStatus.recentEvents.length > 0 && (
            <div className="zs407-guard-events">
              {guardStatus.recentEvents.map((ev, i) => (
                <span key={`${i}/${ev.id}`} className="change-chip chip-new mono">
                  ⚡ {ev.rule ? `${ev.rule}: ` : ''}
                  {zs407KindLabel(ev.kind)}
                  {ev.frequencyHz != null ? ` @ ${hz(ev.frequencyHz)}` : ''}
                  {ev.levelDbm != null ? ` (${localNumber(ev.levelDbm, 1)} dBm)` : ''}
                </span>
              ))}
            </div>
          )}
        </div>
      )}
      {isGuard && (
        <Zs407GuardLive api={desk.api} session={session} sweeps={verified} watch={watch} />
      )}
      {isGuard && <Zs407DetailPanel sweeps={verified} />}
      {error && (
        <p role="alert" className="error-text">
          {t(error)}
        </p>
      )}
      {plot && (
        <>
          <p>
            {t('Latest archived sweep')} · {utc(plot.interval.ended_at)}
          </p>
          <Spectrum
            sweep={plot}
            historyRows={waterfallRows.length ? waterfallRows : undefined}
            onViewChange={isGuard ? setViewRange : undefined}
            belowPlot={
              isGuard && waterfallRows.length >= 2 ? (
                <Waterfall
                  rows={waterfallRows}
                  viewRange={viewRange}
                  hoverHz={hoverHz}
                  onViewChange={setViewRange}
                  onHoverHz={setHoverHz}
                />
              ) : undefined
            }
          />
        </>
      )}
      {isGuard && <Zs407GuardJournal api={desk.api} session={session} />}
    </>
  );
}
