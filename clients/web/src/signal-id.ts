import type { MonitoringEvent } from './types';

/** Operator-facing priority for site RF security. Not a TSCM implant verdict. */
export type SiteAlertPriority = 'unauthorized' | 'authorized_change' | 'reviewed' | 'other';

export function siteAlertPriority(event: MonitoringEvent): SiteAlertPriority {
  if (event.disposition && event.disposition !== 'unreviewed') return 'reviewed';
  if (event.kind === 'authorized_changed') return 'authorized_change';
  if (
    event.kind === 'persistent' ||
    event.kind === 'impulse' ||
    event.kind === 'broadband_change' ||
    event.kind === 'dense_change'
  )
    return 'unauthorized';
  return 'other';
}

export function isUnauthorizedCandidate(event: MonitoringEvent): boolean {
  return siteAlertPriority(event) === 'unauthorized';
}

export function eventPriorityRank(event: MonitoringEvent): number {
  const priority = siteAlertPriority(event);
  switch (priority) {
    case 'unauthorized':
      return 0;
    case 'authorized_change':
      return 1;
    case 'other':
      return 2;
    case 'reviewed':
      return 3;
    default: {
      const _exhaustive: never = priority;
      return _exhaustive;
    }
  }
}

export function sortEventsForGuard(events: readonly MonitoringEvent[]): MonitoringEvent[] {
  return [...events].sort((a, b) => {
    const rank = eventPriorityRank(a) - eventPriorityRank(b);
    if (rank !== 0) return rank;
    return String(b.last_seen).localeCompare(String(a.last_seen));
  });
}

/** Stable operator passport key for repeat appearances within a project session. */
export function signalPassportId(event: MonitoringEvent): string {
  const bw = Math.max(0, Number(event.end_frequency_hz) - Number(event.start_frequency_hz));
  const unit = event.level_unit || 'dBm';
  const plan = event.run_session_id || event.project_id;
  return [plan, String(event.center_frequency_hz), unit, String(bw)].join('|');
}

export function buildEventCardExport(event: MonitoringEvent): Record<string, unknown> {
  return {
    schema: 'ori.event-card.v1',
    exported_at_utc: new Date().toISOString(),
    passport_id: signalPassportId(event),
    site_priority: siteAlertPriority(event),
    event: {
      id: event.id,
      project_id: event.project_id,
      kind: event.kind,
      state: event.state,
      disposition: event.disposition,
      operator_comment: event.operator_comment ?? null,
      first_seen: event.first_seen,
      last_seen: event.last_seen,
      center_frequency_hz: event.center_frequency_hz,
      start_frequency_hz: event.start_frequency_hz,
      end_frequency_hz: event.end_frequency_hz,
      peak_level: event.peak_level,
      level_unit: event.level_unit ?? 'dBm',
      source_count: event.source_count,
      analysis_state: event.analysis?.state ?? null,
      decoded_mode: event.analysis?.decoded_mode ?? null,
      audio_id: event.analysis?.audio?.id ?? null,
    },
    notice:
      'Operator review is required. This card is not an automatic implant or legality verdict.',
  };
}

export function downloadEventCardJson(event: MonitoringEvent): void {
  const payload = buildEventCardExport(event);
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = `ori-event-${event.id}.json`;
  anchor.click();
  URL.revokeObjectURL(url);
}

/** Short local walkthrough scan-plan template. No invented near-field distance metric. */
export function walkthroughScanPlanDraft(siteName: string): {
  name: string;
  description: string;
  bands: { name: string; start_hz: number; stop_hz: number; step_hz: number }[];
} {
  return {
    name: 'Обход помещений',
    description:
      'Short local windows for a site walkthrough on ' +
      (siteName || 'object') +
      '. Impulse-sensitive detection still uses the project baseline; proximity is not measured.',
    bands: [
      { name: 'VHF walk', start_hz: 100_000_000, stop_hz: 108_000_000, step_hz: 10_000 },
      { name: 'UHF walk', start_hz: 400_000_000, stop_hz: 470_000_000, step_hz: 25_000 },
      { name: 'ISM 2.4 walk', start_hz: 2_400_000_000, stop_hz: 2_485_000_000, step_hz: 100_000 },
    ],
  };
}

export const DISPOSITION_CHECKLIST = [
  'Compare peak level and stability across source sweeps',
  'Listen to AF evidence when the receiver path is configured',
  'Mark the finding on the site plan or notes',
  'Choose authorized, investigate, or false_positive',
] as const;

export function shiftJournalSummary(events: readonly MonitoringEvent[]): {
  unauthorized_open: number;
  unreviewed: number;
  authorized_changed: number;
  investigated: number;
  false_positive: number;
  total: number;
} {
  let unauthorized_open = 0,
    unreviewed = 0,
    authorized_changed = 0,
    investigated = 0,
    false_positive = 0;
  for (const event of events) {
    if (event.disposition === 'unreviewed') unreviewed += 1;
    if (event.disposition === 'investigate') investigated += 1;
    if (event.disposition === 'false_positive') false_positive += 1;
    if (event.kind === 'authorized_changed') authorized_changed += 1;
    if (isUnauthorizedCandidate(event)) unauthorized_open += 1;
  }
  return {
    unauthorized_open,
    unreviewed,
    authorized_changed,
    investigated,
    false_positive,
    total: events.length,
  };
}

export function newestUnauthorizedIds(
  previousIds: ReadonlySet<string>,
  events: readonly MonitoringEvent[],
): string[] {
  return events
    .filter((event) => isUnauthorizedCandidate(event) && !previousIds.has(event.id))
    .map((event) => event.id);
}
