import { ZS407_FULL_GRID, zs407PrioritySupported } from './zs407-guard';
import { receiveSession, type ReceiveForm, ZS407_RECEIVE } from './api';
import type { Session, Sweep } from './types';

export type Zs407RuleKind = 'allowed' | 'watch' | 'limit' | 'immediate';

export interface Zs407SiteRule {
  name: string;
  kind: Zs407RuleKind;
  start_hz: number;
  stop_hz: number;
  limit_dbm: number;
}

export interface Zs407GuardForm {
  name: string;
  analyzerPort: string;
  startHz: number;
  stopHz: number;
  stepHz: number;
  rbwHz: number;
  ultra: boolean;
  learn: number;
  marginDb: number;
  siteEnabled: boolean;
  siteName: string;
  reference: string;
  reuse: boolean;
  rules: Zs407SiteRule[];
  priorityHz?: number;
}

export interface Zs407GuardStatus {
  phase: 'learning' | 'checking' | 'armed';
  completed: number;
  required: number;
  armed: boolean;
  reuse: boolean;
  pass: number | null;
  windowIndex: number | null;
  windowTotal: number | null;
  recentEvents: {
    id: string;
    kind: string;
    frequencyHz?: number;
    levelDbm?: number;
    rule?: string;
  }[];
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

export function makeZs407ReferenceId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID().toLowerCase();
  }
  const hex = '0123456789abcdef';
  const parts = [8, 4, 4, 4, 12].map((len) =>
    Array.from({ length: len }, () => hex[Math.floor(Math.random() * 16)]).join(''),
  );
  return parts.join('-');
}

export function zs407Session({
  name,
  analyzerPort,
  startHz,
  stopHz,
  points,
  rbwHz,
}: Pick<ReceiveForm, 'name' | 'analyzerPort' | 'startHz' | 'stopHz' | 'points' | 'rbwHz'>) {
  if (!name.trim() || new TextEncoder().encode(name.trim()).length > 200)
    throw Error('Enter a session name of up to 200 UTF-8 bytes.');
  // Reuse validation of conservative, single-window bounds. Deliberately
  // do not forward other settings (plans, pairing, simulator or control).
  const request = receiveSession({
    name: name.trim(),
    analyzerPort,
    startHz,
    stopHz,
    points,
    rbwHz,
    simulator: false,
    primarySource: 'tinysa',
    receiverPort: '',
    checkEvents: false,
    tinyGrid: false,
  });
  const stream = request.streams[0];
  stream.device = 'tinySA ULTRA+ ZS407';
  stream.settings.receive_profile = ZS407_RECEIVE;
  stream.settings.period_s = 0.05;
  return request;
}

export function zs407GuardSession(form: Zs407GuardForm) {
  const trimmedName = form.name.trim();
  if (!trimmedName || new TextEncoder().encode(trimmedName).length > 200)
    throw Error('Enter a session name of up to 200 UTF-8 bytes.');
  const port = form.analyzerPort.trim();
  if (!port || port.startsWith('sim://'))
    throw Error('Choose a physical tinySA ULTRA+ ZS407 serial port.');
  if (
    !Number.isSafeInteger(form.startHz) ||
    !Number.isSafeInteger(form.stopHz) ||
    !Number.isSafeInteger(form.stepHz) ||
    form.startHz < 100_000 ||
    form.stopHz > 6_000_000_000 ||
    form.stopHz <= form.startHz ||
    form.stepHz < 10_000
  ) {
    throw Error('ZS407 Guard requires 100 kHz–6 GHz bounds and step ≥ 10 kHz.');
  }
  if (form.stopHz > 800_000_000 && !form.ultra) {
    throw Error('Enable Ultra mode for frequencies above 800 MHz.');
  }
  if (![10_000, 30_000, 100_000, 300_000, 600_000, 850_000].includes(form.rbwHz)) {
    throw Error('Choose a supported ZS407 RBW.');
  }
  const extendedLearn = form.siteEnabled && (form.learn === 90 || form.learn === 170);
  if (
    (!extendedLearn && (form.learn < 4 || form.learn > 30)) ||
    form.marginDb < 3 ||
    form.marginDb > 30
  ) {
    throw Error('ZS407 Guard requires 4–30 learning passes and 3–30 dB margin.');
  }

  const settings: Record<string, unknown> = {
    adapter: 'tinysa-serial',
    receive_profile: ZS407_RECEIVE,
    period_s: 0.05,
    zs407_survey: {
      start_hz: form.startHz,
      stop_hz: form.stopHz,
      step_hz: form.stepHz,
      rbw_hz: form.rbwHz,
      ultra: form.ultra,
      learn: form.learn,
      margin_db: form.marginDb,
    },
  };

  if (form.siteEnabled) {
    const site = form.siteName.trim();
    if (!site || site.length > 64) {
      throw Error('Enter a site name (1–64 characters).');
    }
    const ref = form.reference.trim().toLowerCase();
    if (!UUID_RE.test(ref)) {
      throw Error('Site reference must be a valid UUID.');
    }
    if ((form.stopHz - form.startHz) / form.stepHz > 10_000) {
      throw Error('Site profile supports up to 10,001 grid points.');
    }
    const rules = form.rules.map((r) => ({
      name: r.name.trim(),
      kind: r.kind,
      start_hz: Math.round(r.start_hz),
      stop_hz: Math.round(r.stop_hz),
      limit_dbm: Number(r.limit_dbm),
    }));
    for (const r of rules) {
      if (
        !r.name ||
        r.name.length > 64 ||
        r.start_hz < form.startHz ||
        r.stop_hz > form.stopHz ||
        r.start_hz > r.stop_hz ||
        r.limit_dbm < -160 ||
        r.limit_dbm > 0
      ) {
        throw Error('Site rule bounds must lie within the survey band and −160…0 dBm.');
      }
    }
    const priority = form.priorityHz;
    if (
      priority !== undefined &&
      (!zs407PrioritySupported(form) ||
        !Number.isSafeInteger(priority) ||
        priority < ZS407_FULL_GRID.startHz ||
        priority > ZS407_FULL_GRID.stopHz)
    )
      throw Error('Priority frequency must be within 0.1–6000 MHz on the full overview grid.');
    settings.zs407_monitor = {
      version: 1,
      site,
      reference: ref,
      reuse: form.reuse,
      ...(priority !== undefined ? { priority_hz: priority } : {}),
      rules,
    };
  }

  return {
    name: trimmedName,
    metadata: { receive_only: true, hardware_validation: 'not_run' },
    streams: [
      {
        device: 'tinySA ULTRA+ ZS407',
        role: 'spectrum_analyzer' as const,
        level_unit: 'dBm',
        port,
        capabilities: ['sweep', 'waterfall'],
        settings,
      },
    ],
  };
}

export function isZs407Session(session: Session) {
  const stream = session.streams[0],
    settings = stream?.settings;
  return (
    session.streams.length === 1 &&
    !!session.id &&
    !!stream.id &&
    stream.role === 'spectrum_analyzer' &&
    stream.level_unit === 'dBm' &&
    settings?.adapter === 'tinysa-serial' &&
    settings.receive_profile === ZS407_RECEIVE &&
    !('scan_plan' in settings) &&
    !('monitoring_instrument_context' in settings)
  );
}

export function isZs407GuardSession(session: Session): boolean {
  return isZs407Session(session) && typeof session.streams[0]?.settings?.zs407_survey === 'object';
}

export function extractZs407GuardStatus(
  sweep?: Sweep,
  session?: Session,
  earlier: Sweep[] = [],
): Zs407GuardStatus | null {
  const st = sweep?.settings as Record<string, unknown> | undefined;
  const sessSettings = session?.streams[0]?.settings as Record<string, unknown> | undefined;
  const survey = (st?.zs407_survey ?? sessSettings?.zs407_survey) as { learn?: number } | undefined;
  const monitorCfg = (st?.zs407_monitor ?? sessSettings?.zs407_monitor) as
    { reuse?: boolean } | undefined;
  const smart = st?.smart_guard as
    | {
        phase?: string;
        completed?: number;
        required?: number;
        reuse?: boolean;
        events?: Record<string, unknown>[];
      }
    | undefined;
  const fg = st?.field_guard as
    | {
        learn?: number;
        completed?: number;
        armed?: boolean;
        events?: Record<string, unknown>[];
      }
    | undefined;
  if (!survey && !fg && !smart) return null;

  const reuse = Boolean(smart?.reuse ?? monitorCfg?.reuse);
  const required = Number(smart?.required ?? (reuse ? 3 : (fg?.learn ?? survey?.learn ?? 4)));
  const completed = Number(smart?.completed ?? fg?.completed ?? 0);
  const armed = smart?.phase === 'armed' || Boolean(fg?.armed) || completed >= required;
  const phase: Zs407GuardStatus['phase'] = armed ? 'armed' : reuse ? 'checking' : 'learning';

  const eventsOf = (s: Sweep | undefined) => {
    const settings = s?.settings as Record<string, { events?: unknown } | undefined> | undefined;
    // With a site profile the smart events supersede the raw field events.
    const list = settings?.smart_guard?.events ?? settings?.field_guard?.events;
    return Array.isArray(list) ? (list.filter(Boolean) as Record<string, unknown>[]) : [];
  };
  // `earlier` holds preceding windows, oldest first, so events outlive one window.
  const rawEvents = [sweep, ...[...earlier].reverse()].flatMap(eventsOf);
  const recentEvents = rawEvents.slice(0, 12).map((ev, i) => ({
    id: String(ev.id ?? `ev-${i}`),
    kind: String(ev.kind ?? ev.type ?? 'exceedance'),
    // The core writes `hz`; the other names are tolerated for older inputs.
    frequencyHz: [ev.hz, ev.frequency_hz, ev.peak_frequency_hz].find(
      (v): v is number => typeof v === 'number' && Number.isSafeInteger(v),
    ),
    levelDbm:
      typeof ev.level_dbm === 'number'
        ? ev.level_dbm
        : typeof ev.peak_dbm === 'number'
          ? ev.peak_dbm
          : undefined,
    rule: typeof ev.rule === 'string' ? ev.rule : undefined,
  }));

  return {
    phase,
    completed,
    required,
    armed,
    reuse,
    pass: typeof st?.scan_pass === 'number' ? st.scan_pass : null,
    windowIndex: typeof st?.scan_index === 'number' ? st.scan_index : null,
    windowTotal: typeof st?.scan_total === 'number' ? st.scan_total : null,
    recentEvents,
  };
}
