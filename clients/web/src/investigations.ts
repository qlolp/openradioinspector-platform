import type { Api } from './api';
import type { Interval, Session, Stream } from './types';
import { encodePathSegment } from './wire';

export const CANDIDATE_STATES = [
  'new',
  'queued',
  'investigating',
  'resolved',
  'dismissed',
] as const;
export type CandidateState = (typeof CANDIDATE_STATES)[number];
export type InvestigationState =
  'queued' | 'tuning' | 'listening' | 'decoding' | 'completed' | 'failed' | 'cancelled';
export type Hz = number | bigint;

export interface Candidate {
  id: string;
  source_stream_id: string;
  interval: Interval;
  center_frequency_hz: Hz;
  bandwidth_hz?: Hz | null;
  peak_level?: number | null;
  score?: number | null;
  level_unit: string;
  state: CandidateState;
}
export interface Investigation {
  id: string;
  candidate_id: string;
  target_stream_id: string;
  target_frequency_hz: Hz;
  state: InvestigationState;
  priority: number;
  mode?: string | null;
  created_at: string;
  started_at?: string | null;
  ended_at?: string | null;
  result_observation_ids?: string[];
  error?: string | null;
}

export const PAGE_SIZE = 25;
export const POLL_MS = 2000;
export const message = (error: unknown) => (error instanceof Error ? error.message : String(error));
export function streamName(session: Session, id: string) {
  const stream = session.streams.find((item) => item.id === id);
  if (!stream) return id;
  const twin = session.streams.some((item) => item.id !== id && item.device === stream.device);
  return twin ? `${stream.device} · ${stream.port || id}` : stream.device;
}
export const sessionPath = (id: string, route = '') =>
  `/sessions/${encodePathSegment(id)}${route && '/' + route}`;
export const candidatePath = (session: string, id: string, action: string) =>
  sessionPath(session, `candidates/${encodePathSegment(id)}/${action}`);
export const investigationPath = (session: string, id: string, action: string) =>
  sessionPath(session, `investigations/${encodePathSegment(id)}/${action}`);

export const isActive = (job: Investigation) =>
  ['tuning', 'listening', 'decoding'].includes(job.state);
export const isOpen = (job: Investigation) => job.state === 'queued' || isActive(job);
export const canFinish = (job: Investigation) =>
  job.state === 'listening' || job.state === 'decoding';
export const sessionEnded = (session: Session) =>
  session.state === 'stopped' || session.state === 'failed';

/** Active work first, then the core's queue order, then the newest finished items. */
export function orderInvestigations(jobs: Investigation[]): Investigation[] {
  return [
    ...jobs.filter(isActive),
    ...jobs.filter((job) => job.state === 'queued'),
    ...jobs
      .filter((job) => !isOpen(job))
      .sort((a, b) => (b.ended_at ?? b.created_at).localeCompare(a.ended_at ?? a.created_at)),
  ];
}

export const receivers = (session: Session) =>
  session.streams.filter((stream) => stream.role === 'receiver');
export const analyzers = (session: Session) =>
  session.streams.filter(
    (stream) => stream.role === 'spectrum_analyzer' && stream.level_unit === 'dBm',
  );
export const radioStreams = (session: Session) =>
  session.streams.filter((s) => s.role === 'spectrum_analyzer' || s.role === 'receiver');

/** The core refuses investigation starts on guard-owned streams, so prefer another running session. */
export function defaultSession(sessions: Session[], guarded?: string) {
  return (
    sessions.findLast((s) => s.state === 'running' && s.id !== guarded) ??
    sessions.find((s) => s.id === guarded) ??
    sessions.at(-1)
  );
}

function list<T>(value: unknown): T[] {
  if (!Array.isArray(value)) throw Error('Expected an API array');
  return value as T[];
}

export interface QueueSnapshot {
  session: Session;
  candidates: Candidate[];
  more: boolean;
  investigations: Investigation[];
}

export async function readQueue(
  api: Api,
  id: string,
  state: string,
  page: number,
  signal?: AbortSignal,
): Promise<QueueSnapshot> {
  const query = new URLSearchParams({
    limit: String(PAGE_SIZE + 1),
    offset: String(page * PAGE_SIZE),
  });
  if (state) query.set('state', state);
  const [session, candidates, investigations] = await Promise.all([
    api.get<Session>(sessionPath(id), signal),
    api.get(sessionPath(id, `candidates?${query}`), signal),
    api.get(sessionPath(id, 'investigations'), signal),
  ]);
  const rows = list<Candidate>(candidates);
  return {
    session,
    candidates: rows.slice(0, PAGE_SIZE),
    more: rows.length > PAGE_SIZE,
    investigations: list<Investigation>(investigations),
  };
}

export function parseNumber(
  text: string,
  min: number,
  max: number,
  integer: boolean,
): number | undefined {
  const clean = text.trim().replace(',', '.').replace('−', '-');
  if (!/^[-+]?(\d+(\.\d*)?|\.\d+)$/.test(clean)) return undefined;
  const value = Number(clean);
  if (integer && !Number.isSafeInteger(value)) return undefined;
  return value >= min && value <= max ? value : undefined;
}
export const parseHz = (text: string) => parseNumber(text, 1, Number.MAX_SAFE_INTEGER, true);

export function candidateBody(
  stream: Stream,
  fields: { frequency: string; bandwidth: string; level: string },
  now = new Date(),
) {
  const frequency = parseHz(fields.frequency);
  const bandwidth = fields.bandwidth.trim() ? parseHz(fields.bandwidth) : null;
  const level = fields.level.trim()
    ? parseNumber(fields.level, -Number.MAX_VALUE, Number.MAX_VALUE, false)
    : null;
  if (frequency === undefined || bandwidth === undefined || level === undefined) return undefined;
  const at = now.toISOString();
  return {
    source_stream_id: stream.id,
    interval: { started_at: at, ended_at: at },
    center_frequency_hz: frequency,
    bandwidth_hz: bandwidth,
    peak_level: level,
    level_unit: stream.level_unit,
  };
}

export type PolicyKind = 'detection' | 'handoff' | 'completion';
export type PolicyValue = number | string | boolean | null;
export interface PolicyStatus {
  policy: Record<string, PolicyValue> & { enabled: boolean };
  runtime: Record<string, PolicyValue>;
}
export type PolicyField =
  | { key: string; kind: 'number'; min: number; max: number; integer?: boolean }
  | { key: string; kind: 'stream' };
export interface PolicySpec {
  kind: PolicyKind;
  feature: string;
  fields: PolicyField[];
  counters: string[];
  /** Enabling lets the core retune a receiver without asking. */
  confirm: boolean;
}

const interval: PolicyField = { key: 'interval_seconds', kind: 'number', min: 0.1, max: 3600 };
const receiver: PolicyField = { key: 'receiver_stream_id', kind: 'stream' };
const int = (key: string, min: number, max: number): PolicyField => ({
  key,
  kind: 'number',
  min,
  max,
  integer: true,
});
const real = (key: string, min: number, max: number): PolicyField => ({
  key,
  kind: 'number',
  min,
  max,
});

export const POLICIES: PolicySpec[] = [
  {
    kind: 'detection',
    feature: 'automatic_candidate_detection',
    confirm: false,
    fields: [
      { key: 'stream_id', kind: 'stream' },
      real('threshold_dbm', -300, 100),
      int('dedup_bandwidth_hz', 1, 10_000_000_000),
      real('cooldown_seconds', 0, 86400),
      int('max_candidates_per_sweep', 1, 100),
      interval,
    ],
    counters: ['sweeps_processed', 'candidates_created', 'duplicates_suppressed'],
  },
  {
    kind: 'handoff',
    feature: 'automatic_handoff',
    confirm: true,
    fields: [
      receiver,
      int('minimum_priority', 0, 1_000_000),
      int('max_consecutive_failures', 1, 100),
      real('retry_delay_seconds', 0.1, 86400),
      interval,
    ],
    counters: ['successful_dispatches', 'failed_dispatches', 'consecutive_failures'],
  },
  {
    kind: 'completion',
    feature: 'automatic_investigation_completion',
    confirm: false,
    fields: [
      receiver,
      real('minimum_listening_seconds', 0, 86400),
      int('minimum_observations', 1, 1000),
      interval,
    ],
    counters: ['completed_investigations', 'skipped_investigations'],
  },
];

export function policyStreams(spec: PolicySpec, session: Session): Stream[] {
  switch (spec.kind) {
    case 'detection':
      return analyzers(session);
    case 'handoff':
    case 'completion':
      return receivers(session);
    default: {
      const never: never = spec.kind;
      return never;
    }
  }
}

export function policyStatus(value: unknown): PolicyStatus {
  const status = value as PolicyStatus | null;
  if (typeof status?.policy?.enabled !== 'boolean' || typeof status.runtime !== 'object')
    throw Error('Unsupported automation status');
  return status;
}

export const policyText = (value: PolicyValue | undefined) => (value == null ? '' : String(value));

/** Only edited fields are sent, so a concurrent change to another field survives. */
export function policyPatch(spec: PolicySpec, draft: Record<string, string>) {
  const patch: Record<string, PolicyValue> = {};
  const invalid: string[] = [];
  for (const field of spec.fields) {
    if (!Object.hasOwn(draft, field.key)) continue;
    const text = draft[field.key];
    switch (field.kind) {
      case 'stream':
        patch[field.key] = text || null;
        break;
      case 'number': {
        const value = parseNumber(text, field.min, field.max, field.integer === true);
        if (value === undefined) invalid.push(field.key);
        else patch[field.key] = value;
        break;
      }
      default: {
        const never: never = field;
        return never;
      }
    }
  }
  return { patch, invalid };
}
