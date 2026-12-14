import { receiveSession, tinyDutyProfile } from './api';
import { boardProfiles, rfExplorerSession } from './rf-explorer';
import type { Interval, Observation, Session, Sweep } from './types';
import { encodePathSegment, normalizeUTC } from './wire';

export type DutyPlan = 'crosscheck' | 'coverage_split';
export interface DutyForm {
  site?: string;
  room?: string;
  receivePath?: string;
  name: string;
  plan: DutyPlan;
  tinyPort: string;
  rfPort: string;
  arPort: string;
  tinyStart: string;
  tinyStop: string;
  rfStart: string;
  rfStop: string;
  arFrequency: string;
  board: keyof typeof boardProfiles;
}
const integerHz = (value: string) => {
  if (!/^\d+$/.test(value) || !Number.isSafeInteger(Number(value)))
    throw Error('Frequency must be integer Hz');
  return Number(value);
};
function portKey(port: string) {
  const plain = port.trim().replace(/^\\\\[.?]\\/, '');
  return /^com\d+$/i.test(plain) ? plain.toUpperCase() : port.trim();
}
export function buildDutySession(form: DutyForm, { normalDetectorSelection = false } = {}) {
  if (new Set([form.tinyPort, form.rfPort, form.arPort].map(portKey)).size !== 3)
    throw Error('Choose three distinct serial ports.');
  const startHz = integerHz(form.tinyStart),
    stopHz = integerHz(form.tinyStop);
  const rfStart = integerHz(form.rfStart),
    rfStop = integerHz(form.rfStop),
    ar = integerHz(form.arFrequency);
  const tiny = receiveSession({
    name: form.name,
    simulator: false,
    primarySource: 'tinysa',
    checkEvents: true,
    analyzerPort: form.tinyPort,
    receiverPort: form.arPort,
    startHz,
    stopHz,
    rbwHz: 10000,
    points: 112,
    stepHz: 10000,
    tinyGrid: false,
    monitoringReadback: true,
  });
  const rf = rfExplorerSession(form.name, form.rfPort, {
    start: form.rfStart,
    stop: form.rfStop,
    survey: true,
  });
  const board = boardProfiles[form.board];
  if (rfStart < board.low || rfStop > board.high)
    throw Error(
      'The range exceeds this SMA input. Choose the other input or enter a range inside its limits.',
    );
  const overlaps = Math.max(startHz, rfStart) <= Math.min(stopHz, rfStop);
  if (overlaps !== (form.plan === 'crosscheck'))
    throw Error(
      form.plan === 'crosscheck'
        ? 'Crosscheck requires overlapping analyzer ranges.'
        : 'Split coverage requires disjoint analyzer ranges.',
    );
  if (form.plan === 'crosscheck' && (startHz - rfStart) % 10000 !== 0)
    throw Error('Align both 10 kHz grids for crosscheck.');
  if (
    ar < 100000 ||
    ar > 1300000000 ||
    ar % 10 ||
    !((ar >= startHz && ar <= stopHz) || (ar >= rfStart && ar <= rfStop))
  )
    throw Error(
      'Choose an AR-DV1 frequency in a planned range within 0.1–1300 MHz on a 10 Hz step.',
    );
  const [analyzer, receiver] = tiny.streams;
  const profile = {
    site: form.site?.trim() || '',
    room: form.room?.trim() || '',
    receive_path: form.receivePath?.trim() || '',
  };
  const isVisit = Object.values(profile).some(Boolean);
  if (isVisit && Object.values(profile).some((v) => !v || new TextEncoder().encode(v).length > 200))
    throw Error('Enter site, room and antenna path (up to 200 UTF-8 bytes each).');
  return {
    name: rf.name,
    metadata: {
      ...tiny.metadata,
      duty_plan: form.plan,
      ...(isVisit ? { room_visit: profile } : {}),
    },
    streams: [
      analyzer,
      normalDetectorSelection
        ? { ...rf.streams[0], settings: { ...rf.streams[0].settings, detector: 'normal' } }
        : rf.streams[0],
      { ...receiver, settings: { ...receiver.settings, frequency_hz: ar } },
    ],
  };
}
export function isDutySession(session: Session) {
  if (
    session.metadata?.receive_only !== true ||
    !['crosscheck', 'coverage_split'].includes(String(session.metadata?.duty_plan)) ||
    session.streams.length !== 3
  )
    return false;
  return [
    ['tinysa-serial', 'spectrum_analyzer', 'dBm'],
    ['rf-explorer-3g-serial', 'spectrum_analyzer', 'dBm'],
    ['ardv1-serial', 'receiver', 's_meter_count'],
  ].every(([adapter, role, unit]) =>
    session.streams.some(
      (s) =>
        s.settings?.adapter === adapter &&
        s.role === role &&
        s.level_unit === unit &&
        (adapter !== 'tinysa-serial' || tinyDutyProfile(s)),
    ),
  );
}

export interface DutyReference {
  stream_id: string;
  source_kind: 'sweep' | 'observation';
  source_id: string | null;
  level_unit: string;
  frequency_hz: number | null;
  level: number | null;
  interval: Interval | null;
  bin_index: number | null;
}
export interface DutyReading extends DutyReference {
  physical_profile?: {
    profile?: string;
    firmware?: string;
    input?: string;
    detector?: string;
    mode?: string;
  } | null;
  device: string;
  role: string;
  quality: string;
  coverage: 'measured' | 'unmeasured' | 'missing';
  source_href: string | null;
  age_seconds: number | null;
  baseline_p95_dbm: number | null;
  mad_db: number | null;
  excess_db: number | null;
  local_excess_db?: number;
  neighbor_bins?: number;
  flat_sweep?: boolean;
  rbw_hz: number | null;
  step_hz: number | null;
  candidate: boolean;
  settings_readback?: boolean | null;
  rbw_applied_state?: string | null;
  threshold_db?: number | null;
  region_kind?: string | null;
  simulated?: boolean | null;
  baseline_source_ids?: string[];
}
export interface DutyEvidence {
  schema_version: 1;
  session_id: string;
  plan: DutyPlan;
  as_of: string;
  frequency_hz: number | null;
  analysis_state?: string;
  evidence_source?: string;
  acquisition_timing?: { gap_us: number; midpoint_spread_us: number } | null;
  classification: 'insufficient_evidence' | 'observed' | 'candidate' | 'corroborated_candidate';
  sources: DutyReading[];
  alert: false;
}
export function evidenceMatches(
  session: Session,
  evidence: DutyEvidence,
  cursor?: { at: string; frequency_hz: number },
) {
  if (
    evidence?.schema_version !== 1 ||
    evidence.session_id !== session.id ||
    evidence.plan !== session.metadata?.duty_plan ||
    !['insufficient_evidence', 'observed', 'candidate', 'corroborated_candidate'].includes(
      evidence.classification,
    ) ||
    !Array.isArray(evidence.sources) ||
    evidence.sources.length !== session.streams.length
  )
    return false;
  try {
    const timing = evidence.acquisition_timing;
    if (
      timing != null &&
      ![timing.gap_us, timing.midpoint_spread_us].every((v) => Number.isSafeInteger(v) && v >= 0)
    )
      return false;
    const time = normalizeUTC(evidence.as_of);
    if (
      cursor &&
      (normalizeUTC(cursor.at) !== time || cursor.frequency_hz !== evidence.frequency_hz)
    )
      return false;
    return session.streams.every((stream) =>
      evidence.sources.some((row) => {
        if (
          !row ||
          row.stream_id !== stream.id ||
          row.role !== stream.role ||
          row.level_unit !== stream.level_unit ||
          row.source_kind !== (stream.role === 'receiver' ? 'observation' : 'sweep') ||
          !['measured', 'unmeasured', 'missing'].includes(row.coverage) ||
          typeof row.quality !== 'string' ||
          ![
            row.age_seconds,
            row.frequency_hz,
            row.level,
            row.rbw_hz,
            row.step_hz,
            row.excess_db,
            row.baseline_p95_dbm,
            row.mad_db,
          ].every((v) => v === null || Number.isFinite(v))
        )
          return false;
        if (row.interval === null) return row.source_id === null;
        return (
          typeof row.source_id === 'string' &&
          normalizeUTC(row.interval.started_at) <= normalizeUTC(row.interval.ended_at) &&
          normalizeUTC(row.interval.ended_at) <= time
        );
      }),
    );
  } catch {
    return false;
  }
}
export function sourcePath(session: string, row: DutyReading) {
  if (!row.source_id || !row.interval) return;
  const path =
    '/sessions/' +
    encodePathSegment(session) +
    '/streams/' +
    encodePathSegment(row.stream_id) +
    '/duty-source/' +
    row.source_kind +
    '/' +
    encodePathSegment(row.source_id);
  return row.source_href === '/api/v1' + path ? path : undefined;
}
export function verifyOriginal(session: string, row: DutyReference, record: Sweep | Observation) {
  const fail = () => {
    throw Error('Source evidence mismatch');
  };
  if (
    record.session_id !== session ||
    record.stream_id !== row.stream_id ||
    record.id !== row.source_id ||
    record.level_unit !== row.level_unit ||
    !row.interval ||
    normalizeUTC(record.interval.started_at) !== normalizeUTC(row.interval.started_at) ||
    normalizeUTC(record.interval.ended_at) !== normalizeUTC(row.interval.ended_at)
  )
    fail();
  if ('frequencies_hz' in record) {
    if (row.source_kind !== 'sweep' || record.display_only) fail();
    if (row.bin_index !== null || row.level !== null) {
      const index = row.bin_index;
      if (
        index === null ||
        !Number.isSafeInteger(index) ||
        index < 0 ||
        index >= record.levels.length ||
        record.frequencies_hz[index] !== row.frequency_hz ||
        record.levels[index] !== row.level
      )
        fail();
    }
  } else if (
    row.source_kind !== 'observation' ||
    (row.frequency_hz !== null && record.frequency_hz !== row.frequency_hz) ||
    (row.level !== null && record.level !== row.level)
  )
    fail();
  return record;
}
