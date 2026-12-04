import { expect, it } from 'vitest';
import { buildDutySession, isDutySession, verifyOriginal } from '../src/three-instrument';
import { originalJSON, responseValue } from '../src/wire';
import type { Session, Sweep } from '../src/types';

const form = {
  name: 'Bench',
  plan: 'crosscheck' as const,
  tinyPort: 'COM4',
  rfPort: 'COM5',
  arPort: 'COM6',
  tinyStart: '100000000',
  tinyStop: '101110000',
  rfStart: '100000000',
  rfStop: '101110000',
  arFrequency: '100030000',
  board: 'expansion' as const,
};
it('creates a reopenable session with two real analyzer profiles and a separate FM receiver', () => {
  const body = buildDutySession(form);
  expect(body.metadata).toMatchObject({ receive_only: true, duty_plan: 'crosscheck' });
  expect(body.streams).toMatchObject([
    {
      port: 'COM4',
      level_unit: 'dBm',
      settings: { adapter: 'tinysa-serial', points: 112, stop_hz: 101110000, rbw_hz: 10000 },
    },
    {
      port: 'COM5',
      level_unit: 'dBm',
      settings: { adapter: 'rf-explorer-3g-serial', baud: 500000, survey_step_hz: 10000 },
    },
    {
      port: 'COM6',
      level_unit: 's_meter_count',
      settings: { adapter: 'ardv1-serial', frequency_hz: 100030000, mode: 'FM' },
    },
  ]);
  const session: Session = {
    ...body,
    id: 'three',
    state: 'draft',
    streams: body.streams.map((s, i) => ({ ...s, id: 's' + i })),
  };
  expect(isDutySession(session)).toBe(true);
  expect(isDutySession({ ...session, streams: session.streams.slice(0, 2) })).toBe(false);
  expect(isDutySession({ ...session, metadata: {} })).toBe(false);
});
it.each([
  { arPort: 'com5' },
  { rfPort: 'sim://rf' },
  { rfPort: '\\\\.\\COM4' },
  { rfStart: '249000000', rfStop: '250110000' },
  { plan: 'coverage_split' as const },
  { arFrequency: '100030001' },
  { arFrequency: '99990000' },
  { board: 'main' as const },
  { tinyStop: '104000000' },
  { tinyStop: '100005000' },
  { rfStop: '101100000' },
])('rejects conflicting or unrepresentable plans %o', (patch) => {
  expect(() => buildDutySession({ ...form, ...patch })).toThrow();
});
it('preserves exact disjoint endpoints in split survey', () => {
  expect(
    buildDutySession({ ...form, plan: 'coverage_split', rfStart: '249000000', rfStop: '250110000' })
      .streams[1].settings,
  ).toMatchObject({ start_hz: 249000000 });
});
it('decodes and verifies exact archived stream, interval, bin, and level before displaying source', () => {
  const path = '/api/v1/sessions/d/streams/a/duty-source/sweep/x';
  const payload =
    '{"data":{"id":"x","session_id":"d","stream_id":"a","interval":{"started_at":"2026-06-05T12:00:00Z","ended_at":"2026-06-05T12:00:01Z"},"frequencies_hz":[1000000,1010000],"levels":[-92.0,-51.25],"level_unit":"dBm","settings":{"large":18446744073709551616}}}';
  const source = (responseValue(path, payload) as { data: Sweep }).data;
  const ref = {
    stream_id: 'a',
    source_id: 'x',
    source_kind: 'sweep' as const,
    interval: source.interval,
    bin_index: 1,
    frequency_hz: 1010000,
    level: -51.25,
    level_unit: 'dBm',
  };
  expect(() => verifyOriginal('d', ref, source)).not.toThrow();
  expect(originalJSON(source)).toContain('18446744073709551616');
  for (const patch of [
    { stream_id: 'wrong' },
    { bin_index: 0 },
    { source_id: 'old' },
    { level: -50 },
    { interval: { ...source.interval, ended_at: '2026-06-05T12:00:01.000001Z' } },
  ]) {
    expect(() => verifyOriginal('d', { ...ref, ...patch }, source)).toThrow();
  }
});
it('reopens a receiver original outside the review frequency without claiming a reading there', () => {
  const interval = { started_at: '2026-06-05T12:00:00Z', ended_at: '2026-06-05T12:00:01Z' };
  const row = {
    source_id: 'ar-1',
    stream_id: 'ar',
    source_kind: 'observation' as const,
    level_unit: 's_meter_count',
    frequency_hz: null,
    level: null,
    bin_index: null,
    interval,
  };
  const record = {
    id: 'ar-1',
    stream_id: 'ar',
    session_id: 's',
    frequency_hz: 101000000,
    level: 37,
    level_unit: 's_meter_count',
    mode: 'FM',
    interval,
  };
  expect(verifyOriginal('s', row, record)).toBe(record);
  expect(() =>
    verifyOriginal('s', { ...row, frequency_hz: 100000000, level: 37 }, record),
  ).toThrow();
});

it('declines cross-cursor, malformed, and wrong-stream evidence without displaying it', async () => {
  const { evidenceMatches } = await import('../src/three-instrument');
  const body = buildDutySession(form);
  const session = {
    ...body,
    id: 's',
    state: 'draft',
    streams: body.streams.map((s, i) => ({ ...s, id: 's' + i })),
  };
  const report: import('../src/three-instrument').DutyEvidence = {
    schema_version: 1,
    session_id: 's',
    plan: 'crosscheck',
    as_of: '2026-05-01T14:23:00Z',
    frequency_hz: 100010000,
    classification: 'insufficient_evidence',
    alert: false,
    sources: session.streams.map((s) => ({
      stream_id: s.id,
      device: s.device,
      role: s.role,
      level_unit: s.level_unit,
      source_kind: s.role === 'receiver' ? 'observation' : 'sweep',
      source_id: null,
      source_href: null,
      interval: null,
      frequency_hz: null,
      level: null,
      bin_index: null,
      age_seconds: null,
      rbw_hz: null,
      step_hz: null,
      excess_db: null,
      mad_db: null,
      baseline_p95_dbm: null,
      coverage: 'missing',
      quality: 'missing',
      candidate: false,
    })),
  };
  const cursor = { at: '2026-05-01T14:23:00.000000Z', frequency_hz: 100010000 };
  expect(evidenceMatches(session, report, cursor)).toBe(true);
  expect(evidenceMatches(session, report, { ...cursor, frequency_hz: 100000000 })).toBe(false);
  expect(evidenceMatches(session, { ...report, as_of: 'invalid' }, cursor)).toBe(false);
  for (const patch of [
    { stream_id: 'other' },
    { age_seconds: '0.1' },
    { interval: { started_at: 'invalid', ended_at: 'invalid' } },
  ]) {
    const invalid = {
      ...report,
      sources: [{ ...report.sources[0], ...patch }, ...report.sources.slice(1)],
    };
    expect(evidenceMatches(session, invalid as typeof report, cursor)).toBe(false);
  }
});

it.each(['crosscheck', 'coverage_split'] as const)(
  'requests Normal only on a capable node for %s',
  (plan) => {
    const draft = {
      ...form,
      plan,
      ...(plan === 'coverage_split' && { rfStart: '249000000', rfStop: '250110000' }),
    };
    expect(
      buildDutySession(draft, { normalDetectorSelection: true }).streams[1].settings,
    ).toMatchObject({ detector: 'normal', adapter: 'rf-explorer-3g-serial' });
    expect(
      buildDutySession(draft, { normalDetectorSelection: false }).streams[1].settings,
    ).not.toHaveProperty('detector');
  },
);

it('requires a complete room profile only for visits that opt in', () => {
  expect(buildDutySession(form).metadata).not.toHaveProperty('room_visit');
  expect(() => buildDutySession({ ...form, site: 'Office' })).toThrow();
  expect(
    buildDutySession({ ...form, site: 'Office', room: '3', receivePath: ' A ' }).metadata,
  ).toMatchObject({ room_visit: { site: 'Office', room: '3', receive_path: 'A' } });
});
