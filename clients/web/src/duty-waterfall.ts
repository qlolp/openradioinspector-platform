import { useEffect, useState } from 'react';
import type { Api } from './api';
import { prepareSweep } from './pipeline';
import type { DisplaySweep, Sweep } from './types';
import { message } from './useDesk';
import { encodePathSegment, normalizeUTC } from './wire';

const windowSize = 24;
const maxSummaryPages = 8;
const maxOriginalPoints = 131072;
type Summary = Pick<Sweep, 'id' | 'session_id' | 'stream_id' | 'interval' | 'level_unit'> & {
  point_count: number;
};
interface Page {
  items: Summary[];
  next_cursor: string | null;
}
interface Window {
  rows: DisplaySweep[];
  partial: boolean;
}
// Summary end is exclusive on the start UTC. Include a zero-duration sweep exactly at the cursor.
function exclusiveEnd(utc: string) {
  const micros = Number(utc.slice(20, 26));
  if (micros < 999999) return utc.slice(0, 20) + String(micros + 1).padStart(6, '0') + 'Z';
  if (utc === '9999-12-31T23:59:59.999999Z') return;
  return normalizeUTC(new Date(Date.parse(utc.slice(0, 19) + 'Z') + 1000).toISOString());
}
export async function loadDutyWaterfall(
  api: Api,
  session: string,
  stream: string,
  at: string,
  signal: AbortSignal,
): Promise<Window> {
  const utc = normalizeUTC(at),
    end = exclusiveEnd(utc);
  const path = '/sessions/' + encodePathSegment(session);
  const query = new URLSearchParams({ stream_id: stream, limit: String(windowSize) });
  if (end) query.set('end', end);
  const selected: Summary[] = [];
  let partial = false;
  const seen = new Set<string>();
  // Capture the page's ingestion boundary via its opaque continuation. Long overlapping sweeps
  // can start before the cursor and finish after it; they do not occupy a waterfall row there.
  for (let page = 0; page < maxSummaryPages; page++) {
    signal.throwIfAborted();
    const batch = await api.get<Page>(path + '/sweep-summaries?' + query, signal);
    if (!Array.isArray(batch.items) || batch.items.length > windowSize)
      throw Error('Source evidence mismatch');
    for (const summary of batch.items) {
      if (
        summary.session_id !== session ||
        summary.stream_id !== stream ||
        summary.level_unit !== 'dBm' ||
        !summary.id ||
        !Number.isSafeInteger(summary.point_count) ||
        summary.point_count < 1
      )
        throw Error('Source evidence mismatch');
      if (normalizeUTC(summary.interval.ended_at) <= utc && !seen.has(summary.id)) {
        selected.push(summary);
        seen.add(summary.id);
        if (selected.length === windowSize) break;
      }
    }
    if (selected.length === windowSize || !batch.next_cursor) break;
    if (page === maxSummaryPages - 1) {
      partial = true;
      break;
    }
    query.set('after', batch.next_cursor);
  }
  let availablePoints = maxOriginalPoints;
  const refs = selected.filter((row) => {
    if (row.point_count > availablePoints) {
      partial = true;
      return false;
    }
    availablePoints -= row.point_count;
    return true;
  });
  const rows: DisplaySweep[] = [];
  for (let i = 0; i < refs.length; i += 3) {
    signal.throwIfAborted();
    const chunk = await Promise.all(
      refs.slice(i, i + 3).map(async (ref) => {
        const raw = await api.get<Sweep>(
          path +
            '/streams/' +
            encodePathSegment(stream) +
            '/duty-source/sweep/' +
            encodePathSegment(ref.id),
          signal,
        );
        if (
          raw.session_id !== session ||
          raw.stream_id !== stream ||
          raw.id !== ref.id ||
          raw.level_unit !== 'dBm' ||
          raw.display_only ||
          raw.frequencies_hz.length !== ref.point_count ||
          raw.levels.length !== ref.point_count ||
          normalizeUTC(raw.interval.started_at) !== normalizeUTC(ref.interval.started_at) ||
          normalizeUTC(raw.interval.ended_at) !== normalizeUTC(ref.interval.ended_at)
        )
          throw Error('Source evidence mismatch');
        return prepareSweep(raw).sweep;
      }),
    );
    for (const row of chunk) {
      if (row) rows.push(row);
      else partial = true;
    }
  }
  // The API orders by descending start and bytewise ID. Preserve that tie order,
  // then paint earliest completion first, as the live renderer expects.
  rows
    .reverse()
    .sort((a, b) =>
      normalizeUTC(a.interval.ended_at).localeCompare(normalizeUTC(b.interval.ended_at)),
    );
  return { rows, partial };
}
export function useDutyWaterfall(
  api: Api,
  session: string,
  stream: string | undefined,
  at: string | undefined,
) {
  const scope = JSON.stringify([session, stream, at]);
  const [result, setResult] = useState<{ scope: string; value?: Window; error?: string }>();
  useEffect(() => {
    if (!stream || !at) return;
    const controller = new AbortController();
    void loadDutyWaterfall(api, session, stream, at, controller.signal)
      .then((value) => {
        if (!controller.signal.aborted) setResult({ scope, value });
      })
      .catch((cause) => {
        if (!controller.signal.aborted) setResult({ scope, error: message(cause) });
      });
    return () => controller.abort();
  }, [api, scope, session, stream, at]);
  return result?.scope === scope ? result : undefined;
}
