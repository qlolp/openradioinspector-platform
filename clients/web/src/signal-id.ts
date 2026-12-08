import type { BandCoverage, MonitoringEvent } from './types';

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

/** Validated tinySA 10 kHz gridded walkthrough scan plan (<= 1.3 GHz) without proximity claims. */
export function walkthroughTinySaScanPlan(siteName: string): {
  name: string;
  bands: {
    id: string;
    name: string;
    start_hz: number;
    stop_hz: number;
    points: number;
    step_hz: number;
    rbw_hz: number;
    max_revisit_seconds: number;
  }[];
} {
  const trimmed = siteName.trim();
  const title = trimmed ? 'Обход помещений · ' + trimmed : 'Обход помещений';
  return {
    name: [...title].slice(0, 200).join(''),
    bands: [
      {
        id: 'walk_vhf',
        name: 'VHF walk',
        start_hz: 100_000_000,
        stop_hz: 108_000_000,
        points: 801,
        step_hz: 10_000,
        rbw_hz: 10_000,
        max_revisit_seconds: 30,
      },
      {
        id: 'walk_uhf_433',
        name: 'UHF 433 walk',
        start_hz: 430_000_000,
        stop_hz: 440_000_000,
        points: 1001,
        step_hz: 10_000,
        rbw_hz: 10_000,
        max_revisit_seconds: 30,
      },
      {
        id: 'walk_srd_868',
        name: 'SRD 868 walk',
        start_hz: 863_000_000,
        stop_hz: 870_000_000,
        points: 701,
        step_hz: 10_000,
        rbw_hz: 10_000,
        max_revisit_seconds: 30,
      },
    ],
  };
}

export const DISPOSITION_CHECKLIST = [
  'Compare peak level and stability across source sweeps',
  'Listen to AF evidence when the receiver path is configured',
  'Mark the finding on the site plan or notes',
  'Choose authorized, investigate, or false_positive',
] as const;

export function isCoverageGapBand(band: Pick<BandCoverage, 'deadline_missed' | 'state'>): boolean {
  return (
    band.deadline_missed ||
    band.state === 'overdue' ||
    band.state === 'stale' ||
    band.state === 'gap' ||
    band.state === 'coverage_lost'
  );
}

export function shiftJournalSummary(
  events: readonly MonitoringEvent[],
  coverage: readonly BandCoverage[] = [],
): {
  unauthorized_open: number;
  unreviewed: number;
  authorized_changed: number;
  investigated: number;
  false_positive: number;
  coverage_gaps: number;
  overdue_bands: string[];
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
  const overdue_bands = coverage.filter(isCoverageGapBand).map((band) => band.name);
  return {
    unauthorized_open,
    unreviewed,
    authorized_changed,
    investigated,
    false_positive,
    coverage_gaps: overdue_bands.length,
    overdue_bands,
    total: events.length,
  };
}

export function buildShiftJournalExport(
  events: readonly MonitoringEvent[],
  coverage: readonly BandCoverage[] = [],
  meta?: { project_id?: string; project_name?: string; site?: string },
): Record<string, unknown> {
  return {
    schema: 'ori.shift-journal.v1',
    exported_at_utc: new Date().toISOString(),
    project_id: meta?.project_id ?? null,
    project_name: meta?.project_name ?? null,
    site: meta?.site ?? null,
    summary: shiftJournalSummary(events, coverage),
    notice:
      'A coverage gap is not silence. Operator review is required; this journal is not an automatic implant or legality verdict.',
  };
}

export function downloadShiftJournalJson(
  events: readonly MonitoringEvent[],
  coverage: readonly BandCoverage[] = [],
  meta?: { project_id?: string; project_name?: string; site?: string },
): void {
  const payload = buildShiftJournalExport(events, coverage, meta);
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = `ori-shift-journal-${meta?.project_id || 'project'}.json`;
  anchor.click();
  URL.revokeObjectURL(url);
}

export function newestUnauthorizedIds(
  previousIds: ReadonlySet<string>,
  events: readonly MonitoringEvent[],
): string[] {
  return events
    .filter((event) => isUnauthorizedCandidate(event) && !previousIds.has(event.id))
    .map((event) => event.id);
}
