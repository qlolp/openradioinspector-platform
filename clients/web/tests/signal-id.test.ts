import { describe, expect, it } from 'vitest';
import {
  buildEventCardExport,
  eventPriorityRank,
  isUnauthorizedCandidate,
  newestUnauthorizedIds,
  shiftJournalSummary,
  signalPassportId,
  siteAlertPriority,
  sortEventsForGuard,
  walkthroughScanPlanDraft,
} from '../src/signal-id';
import type { MonitoringEvent } from '../src/types';

function event(
  partial: Partial<MonitoringEvent> & Pick<MonitoringEvent, 'id' | 'kind'>,
): MonitoringEvent {
  return {
    project_id: 'p1',
    state: 'open',
    first_seen: '2026-01-01T00:00:00Z',
    last_seen: '2026-01-01T00:01:00Z',
    center_frequency_hz: 100_000_000,
    start_frequency_hz: 99_990_000,
    end_frequency_hz: 100_010_000,
    peak_level: -40,
    source_count: 3,
    disposition: 'unreviewed',
    level_unit: 'dBm',
    ...partial,
  };
}

describe('signal-id helpers', () => {
  it('classifies unauthorized candidates without claiming implants', () => {
    const unknown = event({ id: 'a', kind: 'persistent' });
    const authorized = event({ id: 'b', kind: 'authorized_changed' });
    const reviewed = event({ id: 'c', kind: 'persistent', disposition: 'authorized' });
    expect(siteAlertPriority(unknown)).toBe('unauthorized');
    expect(isUnauthorizedCandidate(unknown)).toBe(true);
    expect(siteAlertPriority(authorized)).toBe('authorized_change');
    expect(siteAlertPriority(reviewed)).toBe('reviewed');
    expect(eventPriorityRank(unknown)).toBeLessThan(eventPriorityRank(authorized));
  });

  it('sorts unauthorized events ahead of reviewed ones', () => {
    const ordered = sortEventsForGuard([
      event({
        id: 'r',
        kind: 'persistent',
        disposition: 'false_positive',
        last_seen: '2026-01-01T00:03:00Z',
      }),
      event({ id: 'u', kind: 'impulse', last_seen: '2026-01-01T00:02:00Z' }),
      event({ id: 'a', kind: 'authorized_changed', last_seen: '2026-01-01T00:04:00Z' }),
    ]);
    expect(ordered.map((item) => item.id)).toEqual(['u', 'a', 'r']);
  });

  it('builds a stable passport and export card', () => {
    const item = event({ id: 'e1', kind: 'dense_change', run_session_id: 's1' });
    expect(signalPassportId(item)).toContain('s1|100000000|dBm|');
    const card = buildEventCardExport(item);
    expect(card.schema).toBe('ori.event-card.v1');
    expect(card.site_priority).toBe('unauthorized');
    expect(String(card.notice)).toMatch(/not an automatic implant/i);
  });

  it('summarizes shift journals and detects fresh unauthorized ids', () => {
    const items = [
      event({ id: '1', kind: 'persistent' }),
      event({ id: '2', kind: 'authorized_changed' }),
      event({ id: '3', kind: 'impulse', disposition: 'investigate' }),
    ];
    expect(shiftJournalSummary(items)).toMatchObject({
      unauthorized_open: 1,
      unreviewed: 2,
      authorized_changed: 1,
      investigated: 1,
      total: 3,
    });
    expect(newestUnauthorizedIds(new Set(['1']), items)).toEqual([]);
    expect(newestUnauthorizedIds(new Set(), items)).toEqual(['1']);
  });

  it('provides a room walkthrough scan-plan draft without proximity claims', () => {
    const draft = walkthroughScanPlanDraft('Warehouse');
    expect(draft.name).toBe('Обход помещений');
    expect(draft.bands).toHaveLength(3);
    expect(draft.description).toMatch(/proximity is not measured/i);
  });
});
