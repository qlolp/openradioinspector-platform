import { expect, test } from '@playwright/test';
import {
  fineScan,
  guardEvent,
  guardSession,
  guardSweep,
  peakSweep,
} from '../tests/zs407-detail-fixture';
import { openDesk } from './helpers';

const envelope = (data: unknown) => ({
  contract: 'openradioinspector-platform',
  contract_version: 1,
  data,
});

// The page keeps polling through these routes. Let in-flight handlers finish
// before teardown disposes of the responses they fetched.
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: 'wait' });
});

test('shows ZS407 event frequencies and fine-scan evidence from the archive', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('ori-modern-locale', 'en'));
  await page.route('**/api/v1/capabilities', async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    for (const flag of [
      'explicit_serial_adapters',
      'graceful_device_stop',
      'tinysa_zs407_receive',
      'tinysa_zs407_guard',
      'tinysa_zs407_monitor',
      'tinysa_zs407_detail',
    ])
      body.data.features[flag] = true;
    await route.fulfill({ response, json: body });
  });
  const missed = fineScan(1, 'w0-5-159');
  missed.levels = missed.levels.map(() => -100);
  let sweeps = [
    guardSweep(0),
    guardSweep(
      1,
      [
        guardEvent({
          version: 1,
          step_hz: 30_000,
          status: 'not_seen',
          ended_at: missed.interval.ended_at,
        }),
      ],
      { detail_scan: missed },
    ),
    peakSweep(2),
    guardSweep(3),
  ];
  const writes: string[] = [];
  await page.route(/\/api\/v1\/sessions(?:\/|\?|$)/, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().method() !== 'GET') {
      writes.push(path);
      return route.abort();
    }
    if (path === '/api/v1/sessions') {
      const response = await route.fetch();
      const body = await response.json();
      body.data.push(guardSession);
      return route.fulfill({ response, json: body });
    }
    if (!path.startsWith('/api/v1/sessions/zs-detail')) return route.continue();
    if (path.endsWith('/sweeps')) return route.fulfill({ json: envelope(sweeps) });
    if (path.endsWith('/workers'))
      return route.fulfill({
        json: envelope([
          {
            session_id: 'zs-detail',
            stream_id: 'zs-stream',
            device: 'tinySA ULTRA+ ZS407',
            adapter: 'tinysa-serial',
            state: 'running',
            alive: true,
            measurements: 200,
          },
        ]),
      });
    return route.fulfill({ json: envelope(path.endsWith('/zs-detail') ? guardSession : []) });
  });

  await openDesk(page);
  await page.getByRole('button', { name: 'ZS407 · open session' }).click();
  const dialog = page.getByRole('dialog');
  const hud = dialog.getByTestId('zs407-guard-hud');
  await expect(hud).toContainText('Pass #8');
  await expect(hud).toContainText('@ 95,498,410 Hz');

  const panel = dialog.getByTestId('zs407-detail');
  const summary = panel.getByTestId('zs407-detail-summary');
  await expect(summary).toHaveText('Peak on recheck · 95.55841 MHz · -53 dBm');
  await expect(panel).toContainText('Narrow peak · visible width ≈ 120 kHz');
  await panel.getByRole('slider', { name: 'Trace point' }).press('ArrowLeft');
  await expect(panel.getByTestId('zs407-detail-sample')).toHaveText('95,528,410 Hz · -58 dBm');

  // The evidence and the inspected point survive later polls.
  sweeps = [guardSweep(4), guardSweep(5)];
  await expect(hud).toContainText('Pass #10');
  await expect(panel.getByTestId('zs407-detail-sample')).toHaveText('95,528,410 Hz · -58 dBm');

  await panel.getByRole('combobox', { name: 'Fine scan' }).selectOption({ index: 1 });
  await expect(summary).toHaveText('No peak seen on recheck');
  await expect(panel.getByRole('img', { name: /Fine scan spectrum/ })).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  expect(await panel.evaluate((e) => e.scrollWidth - e.clientWidth)).toBeLessThanOrEqual(1);
  await page.setViewportSize({ width: 1440, height: 1000 });

  await dialog.getByLabel('Receive session').selectOption('');
  await expect(panel).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Spectrum Guard Wizard (up to 6 GHz)' }).click();
  const hint = dialog.getByTestId('zs407-detail-hint');
  await expect(hint).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Full band 0.1–6000 MHz (Ultra)' }).click();
  await expect(hint).toBeVisible();
  await dialog.getByLabel('Enable site profile, background reuse & custom rules').uncheck();
  await expect(hint).toHaveCount(0);
  expect(writes).toEqual([]);
});
