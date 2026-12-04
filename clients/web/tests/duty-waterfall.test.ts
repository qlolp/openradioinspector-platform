import { expect, it } from 'vitest';
import { Api } from '../src/api';
import { loadDutyWaterfall } from '../src/duty-waterfall';
import type { Sweep } from '../src/types';

const at = '2026-11-22T12:00:20.999999Z';
const stamp = (i: number) => new Date(Date.UTC(2026, 10, 22, 12, 0, 0, i * 1000)).toISOString();
const raw = (id: string, start: string, end = start): Sweep => ({
  id,
  session_id: 'sess',
  stream_id: 'an',
  interval: { started_at: start, ended_at: end },
  level_unit: 'dBm',
  frequencies_hz: [101, 102],
  levels: [-88, -77],
  settings: {},
});
const summary = (s: Sweep) => ({
  id: s.id,
  session_id: s.session_id,
  stream_id: s.stream_id,
  interval: s.interval,
  level_unit: s.level_unit,
  point_count: 2,
});
it('pages past incomplete captures and hydrates exactly 24 finished rows before a microsecond cursor', async () => {
  const older = Array.from({ length: 25 }, (_, i) =>
    raw('old' + i, stamp(0).replace('00.000Z', '00.' + String(i).padStart(6, '0') + 'Z')),
  ).reverse();
  const exact = raw('exact', at);
  const inProgress = Array.from({ length: 22 }, (_, i) =>
    raw('unfinished' + i, stamp(15), stamp(21)),
  );
  const records = [exact, ...inProgress, ...older];
  let count = 0,
    peak = 0,
    detail = 0;
  const get = new Api({
    async request(path, body, signal) {
      expect(body).toBeUndefined();
      expect(signal).toBeInstanceOf(AbortSignal);
      const url = new URL(path, 'http://local');
      const envelope = (data: unknown) => ({
        contract: 'openradioinspector-platform',
        contract_version: 1,
        data,
      });
      if (url.pathname.endsWith('sweep-summaries')) {
        expect(url.searchParams.get('end')).toBe('2026-11-22T12:00:21.000000Z');
        expect(url.searchParams.get('stream_id')).toBe('an');
        const next = url.searchParams.get('after') === 'next';
        return envelope({
          items: (next ? records.slice(24) : records.slice(0, 24)).map(summary),
          next_cursor: next ? null : 'next',
        });
      }
      const record = records.find((row) => row.id === url.pathname.split('/').at(-1))!;
      expect(record.id).not.toContain('unfinished');
      detail++;
      count++;
      peak = Math.max(peak, count);
      await new Promise((r) => setTimeout(r, 1));
      count--;
      return envelope(record);
    },
  });
  const result = await loadDutyWaterfall(get, 'sess', 'an', at, new AbortController().signal);
  expect(result.rows.map((r) => r.id)).toEqual([
    ...older
      .slice(0, 23)
      .reverse()
      .map((r) => r.id),
    'exact',
  ]);
  expect(detail).toBe(24);
  expect(peak).toBeLessThanOrEqual(3);
  expect(result.partial).toBe(false);
});
it('rejects a detail returned from another stream or interval', async () => {
  const source = raw('one', at);
  for (const wrong of [
    { ...source, stream_id: 'another' },
    { ...source, interval: { ...source.interval, ended_at: stamp(21) } },
  ]) {
    const api = new Api({
      async request(path) {
        return {
          contract: 'openradioinspector-platform',
          contract_version: 1,
          data: path.includes('sweep-summaries?')
            ? { items: [summary(source)], next_cursor: null }
            : wrong,
        };
      },
    });
    await expect(
      loadDutyWaterfall(api, 'sess', 'an', at, new AbortController().signal),
    ).rejects.toThrow('Source evidence mismatch');
  }
});

it('keeps large replay rows out of memory and explicitly marks a partial window', async () => {
  const source = raw('huge', at);
  const calls: string[] = [];
  const api = new Api({
    async request(path) {
      calls.push(path);
      return {
        contract: 'openradioinspector-platform',
        contract_version: 1,
        data: { items: [{ ...summary(source), point_count: 1_000_000 }], next_cursor: null },
      };
    },
  });
  const result = await loadDutyWaterfall(api, 'sess', 'an', at, new AbortController().signal);
  expect(result).toEqual({ rows: [], partial: true });
  expect(calls).toHaveLength(1);
});
