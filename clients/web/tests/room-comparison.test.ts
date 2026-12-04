// @vitest-environment happy-dom
import { expect, it } from 'vitest';
import { offlineReport, type Report } from '../src/RoomComparison';

it('exports standalone evidence with escaped notes and resolvable source links', () => {
  const interval = { started_at: '2026-01-01T00:00:00Z', ended_at: '2026-01-01T00:00:01Z' };
  const visit = (id: string) => ({
    id,
    name: id,
    profile: { site: 'Office', room: '3', receive_path: 'A' },
    streams: [{ id: 'stream' }],
    originals: [[{ id: 'raw', stream_id: 'stream', interval }]],
  });
  const coverage = { first: null, last: null, gaps_over_30s: [] };
  const report: Report = {
    schema_version: 1,
    method_version: 'room-survey-v1',
    replay: true,
    reference: visit('ref'),
    current: visit('now'),
    streams: [
      {
        device: 'tinySA',
        level_unit: 'dBm',
        current_stream: 'stream',
        reference_stream: 'stream',
        quality: 'see_grids',
        reference_count: 1,
        current_count: 1,
        coverage,
        reference_coverage: coverage,
        grids: [
          {
            fingerprint: 'grid',
            first_hz: 100,
            last_hz: 100,
            quality: 'comparable',
            episodes: [
              {
                frequency_hz: 100,
                ...interval,
                peak_dbm: -50,
                reference_p95_dbm: -70,
                delta_db: 20,
                observations: 1,
                first_source: 'raw',
                peak_source: 'raw',
                reference_source: 'raw',
                methods: ['repeated-shadow'],
                receiver_observation: null,
              },
            ],
          },
        ],
      },
    ],
  };
  const hidden = offlineReport(report, {}, false);
  expect(new DOMParser().parseFromString(hidden, 'text/html').querySelectorAll('a')).toHaveLength(
    0,
  );
  const note = '<img src=x onerror=alert(1)>';
  const saved = offlineReport(
    report,
    { [JSON.stringify(['stream', 'grid', 100, 'raw'])]: { status: 'Explained', note } },
    false,
  );
  const doc = new DOMParser().parseFromString(saved, 'text/html');
  expect(doc.body.textContent).toContain(note);
  expect(doc.querySelector('script,img,iframe,link')).toBeNull();
  const links = Array.from(doc.querySelectorAll('a'), (e) => e.getAttribute('href')!);
  expect(new Set(links).size).toBe(2);
  for (const link of links)
    expect(doc.querySelector(link)?.textContent).toContain(interval.started_at);
});
