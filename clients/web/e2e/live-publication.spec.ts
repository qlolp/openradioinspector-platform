import { expect, test } from '@playwright/test';
import { writeFile } from 'node:fs/promises';

for (const mode of ['coalesced', 'spaced'] as const) {
  test(`real App retains every applied source marker with ${mode} publication`, async ({
    page,
  }, info) => {
    const errors: string[] = [];
    page.on('pageerror', (error) => errors.push(String(error)));
    await page.addInitScript(() => localStorage.setItem('ori-modern-locale', 'en'));
    await page.goto('./e2e/live-publication.html', { waitUntil: 'networkidle' });
    await page.waitForFunction(
      () => typeof (window as any).runLivePublicationDiagnostic === 'function',
    );
    const result = await page.evaluate(
      (kind) => (window as any).runLivePublicationDiagnostic(kind),
      mode,
    );
    await writeFile(
      info.outputPath('live-publication.json'),
      JSON.stringify({ ...result, pageErrors: errors }, null, 2),
    );
    await info.attach('live-publication.json', {
      body: JSON.stringify(result, null, 2),
      contentType: 'application/json',
    });
    expect(errors).toEqual([]);
    expect(result.maximumPending).toBe(1);
    expect(result.applied.map((row: any) => row.cursor)).toEqual([
      '9007199254740993',
      '9007199254740994',
      '9007199254740995',
    ]);
    expect(result.parsed.map((row: any) => row.id)).toEqual([
      'committed-é-A',
      'committed-é-B',
      'committed-é-C',
    ]);
    expect(result.final.retainedRowsLabel).toContain('3 committed rows');
    expect(result.final.sourceFooter).toBe('committed-é-C');
    expect(result.parsedNegativeZero).toBe(true);
    expect(result.parsedArraysUnchanged).toBe(true);
    expect(result.inputArraysUnchanged).toBe(true);
    expect(result.subscriptionClosed).toBe(true);
    if (mode === 'coalesced') {
      expect(new Set(result.applied.map((row: any) => row.frame)).size).toBe(1);
      expect(result.afterApplied.retainedRowsLabel).toContain('0 committed rows');
      expect(result.afterApplied.marker).toBeNull();
    }
    expect(result.observed.map((row: any) => row.id)).toEqual([
      'committed-é-A',
      'committed-é-B',
      'committed-é-C',
    ]);
    for (const row of result.observed) {
      expect(row.marker).toBe(row.id);
      expect(row.pixels).not.toBeNull();
      expect(row.label).toContain('raw S-meter');
      expect(row.unit).toBe('raw S-meter');
    }
  });
}

test('an eight-sweep replay burst draws every acknowledged source after browser presentation', async ({
  page,
}, info) => {
  await page.goto('./e2e/live-publication.html', { waitUntil: 'networkidle' });
  const result = await page.evaluate(() =>
    (window as any).runLivePublicationDiagnostic('replay-burst'),
  );
  await writeFile(info.outputPath('burst-draws.json'), JSON.stringify(result, null, 2));
  const ids = [...'ABCDEFGH'].map((letter) => 'committed-e\u0301-' + letter);
  expect(result.applied.map((row: any) => row.id)).toEqual(ids);
  expect(result.maximumPending).toBe(1);
  expect(result.observed.map((row: any) => row.id)).toEqual(ids);
  expect(result.observed.every((row: any) => row.id === row.marker && row.pixels !== null)).toBe(
    true,
  );
  expect(new Set(result.observed.map((row: any) => row.frame)).size).toBe(ids.length);
  expect(result.inputArraysUnchanged && result.parsedArraysUnchanged).toBe(true);
});

for (const timeline of [true, false]) {
  const title = timeline
    ? 'an idle live sweep draws in the publication frame and exposes its marker two frames later'
    : 'an idle live sweep without a document timeline keeps the draw RAF and both marker RAFs';
  test(title, async ({ page }, info) => {
    const errors: string[] = [];
    page.on('pageerror', (error) => errors.push(String(error)));
    if (!timeline)
      await page.addInitScript(() => {
        Object.defineProperty(document, 'timeline', { value: undefined });
      });
    await page.goto('./e2e/live-publication.html', { waitUntil: 'networkidle' });
    const result = await page.evaluate(() => (window as any).runLivePublicationDiagnostic('idle'));
    await writeFile(info.outputPath('idle-frames.json'), JSON.stringify(result, null, 2));
    const ids = [...'ABC'].map((letter) => 'committed-e\u0301-' + letter);
    expect(result.applied.map((row: any) => row.id)).toEqual(ids);
    expect(result.observed.map((row: any) => row.id)).toEqual(ids);
    expect(result.publications.map((row: any) => row.total)).toEqual([1, 2, 3]);
    expect(result.submissions.map((row: any) => row.previous)).toEqual(ids.slice(0, 2));
    // A establishes the initial owner. B and C arrive independently on an idle plot.
    for (const index of [1, 2]) {
      const previous = result.observed[index - 1];
      const draw = result.submissions[index - 1];
      const marker = result.observed[index];
      expect(draw.frame).toBeGreaterThan(previous.frame);
      expect(draw.frame).toBe(result.publications[index].frame + (timeline ? 0 : 1));
      expect(draw.marker).toBeNull();
      expect(draw.sourceFooter).toBe(ids[index]);
      expect(draw.pixels).not.toBeNull();
      expect(draw.pixels).not.toBe(previous.pixels);
      expect(marker.pixels).toBe(draw.pixels);
      expect(marker.marker).toBe(ids[index]);
      expect(marker.frame).toBe(draw.frame + 2);
    }
    expect(result.inputArraysUnchanged && result.parsedArraysUnchanged).toBe(true);
    expect(result.subscriptionClosed).toBe(true);
    expect(errors).toEqual([]);
  });
}
