import { useEffect, useRef, useState } from 'react';
import { useArchiveRead } from './RfExplorerOriginals';
import { t } from './i18n';
import { encodePathSegment, stringifyJSON } from './wire';
import type { Desk } from './useDesk';
import type { Session } from './types';
import { Panel } from './components';

type Profile = { site: string; room: string; receive_path: string };
type Raw = { id: string; stream_id: string; interval: { started_at: string; ended_at: string } };
type Visit = {
  id: string;
  name: string;
  profile: Profile;
  streams: { id: string }[];
  originals: Raw[][];
};
interface Episode {
  frequency_hz: number;
  started_at: string;
  ended_at: string;
  peak_dbm: number;
  reference_p95_dbm: number;
  delta_db: number;
  first_source: string;
  peak_source: string;
  reference_source: string;
  observations: number;
  methods: string[];
  second_analyzer?: { id: string; stream_id: string; methods: string[]; offset_us: number } | null;
  receiver_observation: { id: string; stream_id: string; level: number; unit: string } | null;
}
interface Trace {
  frequency_hz: number[];
  current_dbm: number[];
  reference_p95_dbm: number[];
  current_source: string;
}
interface Coverage {
  first: string | null;
  last: string | null;
  gaps_over_30s: { before: string; after: string; seconds: number }[];
}
interface Channel {
  device: string;
  level_unit: string;
  current_stream: string;
  reference_stream: string;
  current_count: number;
  reference_count: number;
  quality: string;
  excluded_current?: number;
  excluded_reference?: number;
  coverage: Coverage;
  reference_coverage: Coverage;
  grids: {
    fingerprint: string;
    first_hz: number;
    last_hz: number;
    quality: string;
    episodes: Episode[];
    trace?: Trace;
  }[];
}
export interface Report {
  schema_version: number;
  method_version: string;
  replay: boolean;
  current: Visit;
  reference: Visit;
  streams: Channel[];
}
interface Review {
  status: string;
  note: string;
  reviewed_at?: string;
}
type Decisions = Record<string, Review>;
const dispositions = ['Open', 'Recheck requested', 'Explained', 'Unresolved'];
const quality: Record<string, string> = {
  comparable: 'Comparable',
  overlapping_observations: 'Overlapping measurement times',
  missing_observations: 'Missing measurements',
  receiver_context: 'Receiver observations',
  see_grids: 'Measured windows',
  receive_path_changed: 'Antenna or receive path changed',
  insufficient_baseline: 'Insufficient reference measurements',
  reference_not_earlier: 'Reference must precede this visit',
  grid_or_settings_changed: 'Different grid or settings',
  missing_current_grid: 'Window missing in current visit',
  no_qualified_sweeps: 'No qualified sweeps',
};

function Traces({ trace }: { trace: Trace }) {
  const [mode, setMode] = useState('levels');
  const diff = trace.current_dbm.map((v, i) => v - trace.reference_p95_dbm[i]);
  const lines = mode === 'levels' ? [trace.reference_p95_dbm, trace.current_dbm] : [diff];
  const min = Math.floor(
    Math.min(...lines.map((line) => line.reduce((a, b) => Math.min(a, b), Infinity))),
  );
  const max = Math.max(
    min + 1,
    Math.ceil(Math.max(...lines.map((line) => line.reduce((a, b) => Math.max(a, b), -Infinity)))),
  );
  const freq = trace.frequency_hz;
  return (
    <figure>
      <figcaption>{t('Reference p95 / current / difference')}</figcaption>
      <label>
        {t('Trace')}{' '}
        <select value={mode} onChange={(e) => setMode(e.target.value)}>
          <option value="levels">{t('Reference and current')} (dBm)</option>
          <option value="delta">{t('Difference')} (dB)</option>
        </select>
      </label>
      <svg
        role="img"
        aria-label={t('Room comparison spectrum')}
        viewBox="0 0 800 120"
        width="100%"
        height="120"
      >
        {lines.map((line, k) => (
          <polyline
            key={k}
            fill="none"
            stroke={lines.length > 1 && !k ? '#86929a' : 'currentColor'}
            strokeDasharray={lines.length > 1 && !k ? '5 3' : undefined}
            strokeWidth="2"
            points={line
              .map(
                (v, i) =>
                  `${((freq[i] - freq[0]) * 798) / Math.max(1, freq[freq.length - 1] - freq[0]) + 1},${117 - (114 * (v - min)) / (max - min)}`,
              )
              .join(' ')}
          />
        ))}
      </svg>
      <small>
        {freq[0]}–{freq[freq.length - 1]} Hz · {min}…{max} {mode === 'levels' ? 'dBm' : 'dB'} ·{' '}
        {mode === 'levels' && t('Dashed line: reference p95')}
      </small>
    </figure>
  );
}

function Original({
  visit,
  stream,
  id,
  label,
}: {
  visit: Visit;
  stream: string;
  id: string;
  label: string;
}) {
  const [open, setOpen] = useState(false);
  const bucket = visit.streams.findIndex((s) => s.id === stream);
  const raw = open ? visit.originals[bucket]?.find((r) => r.id === id) : undefined;
  return (
    <details onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>
        {t(label)} · {id}
      </summary>
      {open && <pre>{raw ? stringifyJSON(raw) : t('Missing measurements')}</pre>}
    </details>
  );
}

const decisionKey = (s: Channel, g: string, e: Episode) =>
  JSON.stringify([s.current_stream, g, e.frequency_hz, e.first_source]);
function download(body: string, type: string, file: string) {
  const url = URL.createObjectURL(new Blob([body], { type }));
  const link = document.createElement('a');
  link.href = url;
  link.download = file;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

function corroboration(e: Episode, shadow: boolean) {
  return (
    Number(!!e.receiver_observation) +
    Number(!!e.second_analyzer && (shadow || e.second_analyzer.methods.includes('robust-city-v1')))
  );
}

function Results({
  report,
  decisions,
  shadow = false,
  setDecision,
}: {
  report: Report;
  decisions: Decisions;
  shadow?: boolean;
  setDecision?: (id: string, value: Review) => void;
}) {
  return (
    <article>
      <h3>
        {report.current.profile.site} · {report.current.profile.room}
      </h3>
      <p>
        {t('Reference visit')}: {report.reference.name} · {report.reference.profile.receive_path}
        <br />
        {t('Current visit')}: {report.current.name} · {report.current.profile.receive_path}
      </p>
      <p>
        {report.method_version} · {t(report.replay ? 'Replay' : 'Physical measurements')} ·{' '}
        {t('RF exposure per frequency is unknown.')}
      </p>
      {report.streams.map((s) => (
        <section key={s.current_stream}>
          <h4>
            {s.device} · {s.level_unit}
          </h4>
          <p>
            {t(quality[s.quality])} · {t('Reference / current measurements')}: {s.reference_count} /{' '}
            {s.current_count}
          </p>
          {[s.reference_coverage, s.coverage].map((c, i) => (
            <details key={i}>
              <summary>
                {t(i ? 'Current visit' : 'Reference visit')} · {c.first ?? '—'} – {c.last ?? '—'} ·{' '}
                {t('Gaps over 30 s')}: {c.gaps_over_30s.length}
              </summary>
              {c.gaps_over_30s.map((g) => (
                <p key={g.before}>
                  {g.after} → {g.before} · {g.seconds} s
                </p>
              ))}
            </details>
          ))}
          {!!((s.excluded_current ?? 0) + (s.excluded_reference ?? 0)) && (
            <p>
              {t('Excluded measurements (reference / current)')}: {s.excluded_reference} /{' '}
              {s.excluded_current}
            </p>
          )}
          {s.grids.map((g) => (
            <section key={g.fingerprint}>
              <h5>
                {g.first_hz}–{g.last_hz} Hz · {t(quality[g.quality])}
              </h5>
              {g.trace && <Traces trace={g.trace} />}
              {g.quality === 'comparable' &&
                !g.episodes.some((e) => shadow || e.methods.includes('robust-city-v1')) && (
                  <p>{t('No episodes for the selected methods.')}</p>
                )}
              {g.episodes
                .filter((e) => shadow || e.methods.includes('robust-city-v1'))
                .sort(
                  (a, b) =>
                    corroboration(b, shadow) - corroboration(a, shadow) ||
                    b.delta_db - a.delta_db ||
                    a.started_at.localeCompare(b.started_at),
                )
                .map((e) => {
                  const id = decisionKey(s, g.fingerprint, e);
                  const review = decisions[id] ?? { status: 'Open', note: '' };
                  return (
                    <details key={id}>
                      <summary>
                        {e.frequency_hz} Hz · {Number(e.delta_db).toFixed(1)} dB ·{' '}
                        {t(review.status)}
                      </summary>
                      <p>
                        {e.started_at} – {e.ended_at} · {e.peak_dbm} dBm · p95 {e.reference_p95_dbm}{' '}
                        dBm · {e.observations} × · {e.methods.map((m) => t(m)).join(', ')}
                      </p>
                      <Original
                        visit={report.current}
                        stream={s.current_stream}
                        id={e.peak_source}
                        label="Current original"
                      />
                      <Original
                        visit={report.reference}
                        stream={s.reference_stream}
                        id={e.reference_source}
                        label="Reference original"
                      />
                      {e.second_analyzer &&
                        (shadow || e.second_analyzer.methods.includes('robust-city-v1')) && (
                          <>
                            <p>
                              {t('Second analyzer')} ·{' '}
                              {e.second_analyzer.methods.map((m) => t(m)).join(', ')} · Δt{' '}
                              {e.second_analyzer.offset_us / 1000} ms
                            </p>
                            <Original
                              visit={report.current}
                              stream={e.second_analyzer.stream_id}
                              id={e.second_analyzer.id}
                              label="Second analyzer original"
                            />
                          </>
                        )}
                      {e.receiver_observation && (
                        <>
                          <p>
                            AR-DV1 · {e.receiver_observation.level} {t('s_meter_count')}
                          </p>
                          <Original
                            visit={report.current}
                            stream={e.receiver_observation.stream_id}
                            id={e.receiver_observation.id}
                            label="Receiver original"
                          />
                        </>
                      )}
                      {setDecision ? (
                        <>
                          <label>
                            {t('Disposition')}
                            <select
                              value={review.status}
                              onChange={(ev) =>
                                setDecision(id, { ...review, status: ev.target.value })
                              }
                            >
                              {dispositions.map((d) => (
                                <option key={d} value={d}>
                                  {t(d)}
                                </option>
                              ))}
                            </select>
                          </label>
                          <label>
                            {t('Operator note')}
                            <textarea
                              maxLength={1000}
                              value={review.note}
                              onChange={(ev) =>
                                setDecision(id, { ...review, note: ev.target.value })
                              }
                            />
                          </label>
                        </>
                      ) : (
                        <p>
                          {t(review.status)} · {review.note}
                        </p>
                      )}
                    </details>
                  );
                })}
            </section>
          ))}
        </section>
      ))}
    </article>
  );
}

export function offlineReport(report: Report, decisions: Decisions, shadow: boolean) {
  const doc = document.implementation.createHTMLDocument(t('Room comparison'));
  const meta = doc.createElement('meta');
  meta.setAttribute('charset', 'utf-8');
  doc.head.prepend(meta);
  const style = doc.createElement('style');
  style.textContent =
    'body{font:16px system-ui;margin:2rem auto;max-width:72rem;padding:1rem}pre{white-space:pre-wrap;overflow-wrap:anywhere}details{margin:.5rem 0}a{margin-right:1rem}';
  doc.head.append(style);
  const add = (parent: HTMLElement, tag: string, text: string) => {
    const el = doc.createElement(tag);
    el.textContent = text;
    parent.append(el);
    return el;
  };
  add(
    doc.body,
    'h1',
    t('Room comparison') +
      ' · ' +
      report.current.profile.site +
      ' / ' +
      report.current.profile.room,
  );
  add(
    doc.body,
    'p',
    report.method_version +
      ' · ' +
      t(report.replay ? 'Replay' : 'Physical measurements') +
      ' · ' +
      t('RF exposure per frequency is unknown.'),
  );
  const appendix = doc.createElement('section');
  const anchors = new Map<string, string>();
  for (const visit of [report.reference, report.current]) {
    add(
      doc.body,
      'p',
      t(visit === report.reference ? 'Reference visit' : 'Current visit') +
        ' · ' +
        visit.name +
        ' · ' +
        visit.profile.receive_path,
    );
    const heading = add(appendix, 'details', '');
    add(heading, 'summary', visit.name + ' · ' + t('Original measurements'));
    for (const bucket of visit.originals)
      for (const raw of bucket) {
        const id = 'record-' + anchors.size;
        anchors.set(JSON.stringify([visit.id, raw.stream_id, raw.id]), id);
        const entry = add(heading, 'details', '');
        entry.id = id;
        add(entry, 'summary', raw.id);
        add(entry, 'pre', stringifyJSON(raw));
      }
  }
  const link = (parent: HTMLElement, visit: Visit, stream: string, id: string, label: string) => {
    const anchor = anchors.get(JSON.stringify([visit.id, stream, id]));
    if (!anchor) throw Error('Missing original');
    const el = add(parent, 'a', t(label) + ' · ' + id);
    el.setAttribute('href', '#' + anchor);
  };
  for (const s of report.streams) {
    add(doc.body, 'h2', s.device + ' · ' + s.level_unit);
    add(doc.body, 'p', t(quality[s.quality]) + ' · ' + s.reference_count + ' / ' + s.current_count);
    add(
      doc.body,
      'p',
      t('Excluded measurements (reference / current)') +
        ' · ' +
        (s.excluded_reference ?? 0) +
        ' / ' +
        (s.excluded_current ?? 0),
    );
    for (const [label, c] of [
      ['Reference visit', s.reference_coverage],
      ['Current visit', s.coverage],
    ] as const) {
      add(
        doc.body,
        'p',
        t(label) +
          ' · ' +
          (c.first ?? '—') +
          ' – ' +
          (c.last ?? '—') +
          ' · ' +
          t('Gaps over 30 s') +
          ' ' +
          c.gaps_over_30s.length,
      );
      for (const gap of c.gaps_over_30s)
        add(doc.body, 'p', gap.after + ' → ' + gap.before + ' · ' + gap.seconds + ' s');
    }
    for (const g of s.grids) {
      add(doc.body, 'h3', g.first_hz + '–' + g.last_hz + ' Hz · ' + t(quality[g.quality]));
      if (g.trace) {
        const trace = g.trace;
        const entry = add(doc.body, 'details', '');
        add(entry, 'summary', t('Reference p95 / current / difference'));
        add(
          entry,
          'pre',
          'Hz  | p95 dBm | dBm | Δ dB\n' +
            trace.frequency_hz
              .map((f, i) =>
                [
                  f,
                  trace.reference_p95_dbm[i],
                  trace.current_dbm[i],
                  trace.current_dbm[i] - trace.reference_p95_dbm[i],
                ].join('  | '),
              )
              .join('\n'),
        );
      }
      for (const e of g.episodes) {
        const review = decisions[decisionKey(s, g.fingerprint, e)];
        if (!shadow && !review && !e.methods.includes('robust-city-v1')) continue;
        add(doc.body, 'h4', e.frequency_hz + ' Hz · ' + e.delta_db.toFixed(1) + ' dB');
        add(
          doc.body,
          'p',
          e.started_at + ' – ' + e.ended_at + ' · ' + e.methods.map((m) => t(m)).join(', '),
        );
        add(
          doc.body,
          'p',
          t(review?.status ?? 'Open') +
            ' · ' +
            (review?.note ?? '') +
            ' ' +
            (review?.reviewed_at ?? ''),
        );
        link(doc.body, report.current, s.current_stream, e.peak_source, 'Current original');
        link(
          doc.body,
          report.reference,
          s.reference_stream,
          e.reference_source,
          'Reference original',
        );
        if (e.second_analyzer && (shadow || e.second_analyzer.methods.includes('robust-city-v1'))) {
          add(
            doc.body,
            'p',
            t('Second analyzer') +
              ' · ' +
              e.second_analyzer.methods.map((m) => t(m)).join(', ') +
              ' · Δt ' +
              e.second_analyzer.offset_us / 1000 +
              ' ms',
          );
          link(
            doc.body,
            report.current,
            e.second_analyzer.stream_id,
            e.second_analyzer.id,
            'Second analyzer original',
          );
        }
        if (e.receiver_observation)
          link(
            doc.body,
            report.current,
            e.receiver_observation.stream_id,
            e.receiver_observation.id,
            'Receiver original',
          );
      }
    }
  }
  doc.body.append(appendix);
  return '<!doctype html>' + doc.documentElement.outerHTML;
}

function ReviewDesk({ report }: { report: Report }) {
  const key =
    'ori-room-review:' +
    JSON.stringify([report.method_version, report.reference.id, report.current.id]);
  const [decisions, setDecisions] = useState<Decisions>(() => {
    try {
      return JSON.parse(localStorage.getItem(key) ?? '{}') ?? {};
    } catch {
      return {};
    }
  });
  const [error, setError] = useState('');
  const [shadow, setShadow] = useState(false);
  function edit(id: string, value: Review) {
    const next = { ...decisions, [id]: { ...value, reviewed_at: new Date().toISOString() } };
    setDecisions(next);
    try {
      localStorage.setItem(key, JSON.stringify(next));
      setError('');
    } catch {
      setError('Local save failed. Export this report before closing.');
    }
  }
  function html() {
    try {
      download(offlineReport(report, decisions, shadow), 'text/html', 'room-survey.html');
    } catch {
      setError('Export failed');
    }
  }
  return (
    <>
      <label>
        <input type="checkbox" checked={shadow} onChange={(e) => setShadow(e.target.checked)} />
        {t('Include experimental-only episodes')}
      </label>
      <Results report={report} decisions={decisions} shadow={shadow} setDecision={edit} />
      <button onClick={() => void html()}>{t('Save offline report')}</button>{' '}
      <button
        onClick={() =>
          download(stringifyJSON({ report, decisions }), 'application/json', 'room-survey.json')
        }
      >
        {t('Export JSON')}
      </button>
      {error && <p role="alert">{t(error)}</p>}
    </>
  );
}

export function RoomComparisonPanel({
  desk,
  current,
  sessions,
}: {
  desk: Desk;
  current: Session;
  sessions: Session[];
}) {
  const profile = current.metadata?.room_visit as Profile;
  const [reference, setReference] = useState('');
  const options = sessions.filter((s) => {
    const p = s.metadata?.room_visit as Profile | undefined;
    return (
      s.id !== current.id &&
      p?.site === profile.site &&
      p?.room === profile.room &&
      !!s.metadata?.replay === !!current.metadata?.replay
    );
  });
  const path = options.some((s) => s.id === reference)
    ? '/sessions/' +
      encodePathSegment(current.id) +
      '/room-comparison?' +
      new URLSearchParams({ reference })
    : undefined;
  const [revision, refresh] = useState(0);
  const retries = useRef(0);
  useEffect(() => {
    retries.current = 0;
  }, [path]);
  const read = useArchiveRead<Report>(desk.api, path, 0, false, revision);
  useEffect(() => {
    if (
      !path ||
      !read?.code ||
      !['analysis_busy', 'acquisition_pressure', 'archive_queue_full'].includes(read.code) ||
      retries.current >= 4
    )
      return;
    const timer = setTimeout(
      () => {
        retries.current++;
        refresh((n) => n + 1);
      },
      600 * 2 ** retries.current,
    );
    return () => clearTimeout(timer);
  }, [path, read]);
  return (
    <Panel title={t('Room comparison')} eyebrow={profile.room}>
      <label>
        {t('Reference visit')}
        <select
          aria-label={t('Reference visit')}
          value={reference}
          onChange={(e) => setReference(e.target.value)}
        >
          <option value="">{t('Select a session')}</option>
          {options.map((s) => (
            <option key={s.id} value={s.id}>
              {s.name}
            </option>
          ))}
        </select>
      </label>
      {!options.length && <p>{t('Record another visit to this room to compare measurements.')}</p>}
      {path && !read && <p role="status">{t('Loading measurements')}</p>}
      {read?.error && <p role="alert">{read.error}</p>}
      {path && <button onClick={() => refresh((n) => n + 1)}>{t('Refresh comparison')}</button>}
      {read?.value && <ReviewDesk key={path} report={read.value} />}
    </Panel>
  );
}
