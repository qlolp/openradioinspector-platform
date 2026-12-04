import { ApiError, type Api } from './api';
import { utc } from './components';
import { t } from './i18n';
import { readObservation } from './ReceiverPanorama';
import type { MonitoringEvent, Observation, Page, Sweep } from './types';
import { encodePathSegment, normalizeUTC } from './wire';

type SourceRef = {
  sweep_id?: string;
  observation_id?: string;
  session_id?: string;
  stream_id?: string;
};
export type SourceLocations =
  import('../../../contracts/generated/typescript/runtime').ColdSourceLocations;
function ambiguous(report: SourceLocations) {
  return report.status === 'ambiguous_source' || report.truncated;
}
type Restored = { restoredFrom?: SourceLocations['locations'][number] };
type FoundSource =
  | ({ sweep: Sweep } & Restored)
  | ({ observation: Observation } & Restored)
  | { catalog: SourceLocations };

export async function readProjectSweep(
  api: Api,
  project: string,
  id: string,
  signal: AbortSignal,
  ref?: SourceRef,
) {
  const row = await api.project<Sweep>(
    project,
    'history/' + encodePathSegment(id),
    undefined,
    signal,
  );
  if (
    row.id !== id ||
    (ref?.session_id && row.session_id !== ref.session_id) ||
    (ref?.stream_id && row.stream_id !== ref.stream_id)
  )
    throw Error('Source evidence mismatch');
  return row;
}

export async function readEventSource(
  api: Api,
  project: string,
  event: MonitoringEvent,
  catalogAvailable: boolean,
  signal: AbortSignal,
): Promise<FoundSource> {
  const peak = event.peak_source;
  const receiver =
    event.level_unit === 's_meter_count' || (!event.level_unit && !!peak?.observation_id);
  const key = receiver ? 'observation_id' : 'sweep_id',
    kind = receiver ? 'observation' : 'sweep';
  let ref: SourceRef | undefined = peak?.[key]
    ? peak
    : event.source_refs?.findLast((source) => source[key]);
  if (!ref && !receiver) {
    const page = await api.project<Page<SourceRef>>(
      project,
      'events/' + encodePathSegment(event.id) + '/sources?limit=1',
      undefined,
      signal,
    );
    signal.throwIfAborted();
    ref = page.items[0];
  }
  const id = ref?.[key],
    session = ref?.session_id ?? event.run_session_id;
  if (!id || !ref)
    throw Error(
      receiver
        ? 'No original observation is available for this event'
        : 'No original sweep is available for this event',
    );
  try {
    if (receiver) {
      if (!session || !ref.stream_id) throw Error('Source evidence mismatch');
      return { observation: await readObservation(api, session, ref.stream_id, id, signal) };
    }
    return {
      sweep: await readProjectSweep(api, project, id, signal, { ...ref, session_id: session }),
    };
  } catch (cause) {
    const missing =
      cause instanceof ApiError
        ? [
            'not_found',
            'monitoring_not_found',
            'sweep_not_found',
            'observation_not_found',
          ].includes(cause.code)
        : cause instanceof Error && cause.message === 'Core HTTP 404';
    if (!missing || !catalogAvailable || !session || signal.aborted) throw cause;
  }
  const base = '/sessions/' + encodePathSegment(session) + '/archive/';
  const locationsPath = base + 'locations?' + new URLSearchParams({ kind, source_id: id });
  async function locate() {
    const report = await api.get<SourceLocations>(locationsPath, signal);
    signal.throwIfAborted();
    const found = report.status === 'located' || report.status === 'ambiguous_source';
    if (
      report.session_id !== session ||
      report.kind !== kind ||
      report.source_id !== id ||
      found !== report.locations.length > 0
    )
      throw Error('Source evidence mismatch');
    return report;
  }
  const catalog = await locate();
  if (ambiguous(catalog)) return { catalog };
  if (catalog.locations.some((where) => ref.stream_id && where.stream_id !== ref.stream_id))
    throw Error('Source evidence mismatch');
  const checked = new Set<string>();
  for (const where of catalog.locations) {
    if (!where.restored_registered || checked.has(where.sha256)) continue;
    checked.add(where.sha256);
    let original: Observation | Sweep;
    try {
      original = await api.get<Observation | Sweep>(
        base +
          'original?' +
          new URLSearchParams({ kind, source_id: id, segment_sha256: where.sha256 }),
        signal,
      );
    } catch (cause) {
      if (signal.aborted) throw cause;
      if (cause instanceof ApiError && cause.code === 'ambiguous_archived_source')
        return { catalog: await locate() };
      // A registered restore may have been detached or changed after lookup.
      // Keep the catalogued media address when the core cannot verify the file.
      continue;
    }
    if (
      original.id !== id ||
      original.session_id !== session ||
      original.stream_id !== where.stream_id ||
      normalizeUTC(original.interval.started_at) !== normalizeUTC(where.started_at) ||
      normalizeUTC(original.interval.ended_at) !== normalizeUTC(where.ended_at) ||
      original.level_unit !== (receiver ? 's_meter_count' : (event.level_unit ?? 'dBm'))
    )
      continue;
    if (receiver && 'frequency_hz' in original)
      return { observation: original, restoredFrom: where };
    if (!receiver && 'frequencies_hz' in original) return { sweep: original, restoredFrom: where };
  }
  return { catalog };
}

export function EventSourceLocation({ report }: { report: SourceLocations }) {
  return (
    <section className="archive-budget" aria-label={t('Archived source location')}>
      <h3>{t('Archived source location')}</h3>
      <code className="break">{report.source_id}</code>
      {report.locations.length > 0 ? (
        <>
          <p>
            {t(
              ambiguous(report)
                ? 'Multiple catalogue candidates. Match the event to a node and read the chosen segment locally.'
                : report.locations.some((where) => where.restored_registered)
                  ? 'The registered copy could not be verified. Register the segment again from the listed volume.'
                  : 'Mount the listed volume on the recording node and register a verified local copy.',
            )}
          </p>
          {!ambiguous(report) && (
            <p className="mono break">
              <code>
                radioinspector-archive-history register-restored {t('CATALOG SEGMENT_SHA256 MOUNT')}
              </code>
            </p>
          )}
          <ul>
            {report.locations.map((where) => (
              <li key={JSON.stringify([where.node, where.sha256, where.volume_id])}>
                <strong>{where.volume_label || where.volume_id}</strong> · {where.utc_day} UTC
                <small>
                  {where.node} · {t('Volume ID')} <code>{where.volume_id}</code>
                  <br />
                  {utc(where.started_at)} → {utc(where.ended_at)}
                  <br />
                  SHA-256 <code className="break">{where.sha256}</code>
                </small>
              </li>
            ))}
          </ul>
          {report.truncated && <p>{t('The catalogue has additional matches.')}</p>}
        </>
      ) : (
        <p>
          {t(
            report.status === 'not_found'
              ? 'The catalogue has no location for this original.'
              : 'The recording node could not read its archive catalogue.',
          )}
        </p>
      )}
    </section>
  );
}
