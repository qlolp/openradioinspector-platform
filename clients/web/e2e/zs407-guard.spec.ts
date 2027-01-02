import { expect, test, type Page } from '@playwright/test';
import { guardEvent } from '../tests/zs407-detail-fixture';
import {
  alarmEvent,
  fullSweep,
  historyPage,
  journalRow,
  priorityEvent,
  prioritySession,
} from '../tests/zs407-journal-fixture';
import { openDesk } from './helpers';

const envelope = (data: unknown) => ({
  contract: 'openradioinspector-platform',
  contract_version: 1,
  data,
});

async function mockCore(page: Page, locale: string) {
  await page.addInitScript((l) => {
    localStorage.setItem('ori-modern-locale', l);
    const seen: string[] = [];
    Object.assign(window, { zsNotices: seen });
    class FakeNotification {
      static permission = 'default';
      static async requestPermission() {
        FakeNotification.permission = 'granted';
        return 'granted';
      }
      constructor(title: string, o: { body: string }) {
        seen.push(`${title}: ${o.body}`);
      }
    }
    Object.defineProperty(window, 'Notification', { value: FakeNotification });
    document.hasFocus = () => false;
  }, locale);
  await page.route('**/api/v1/capabilities', async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    for (const flag of [
      'explicit_serial_adapters',
      'graceful_device_stop',
      'tinysa_zs407_receive',
      'tinysa_zs407_guard',
      'tinysa_zs407_monitor',
    ])
      body.data.features[flag] = true;
    await route.fulfill({ response, json: body });
  });
  const rule = locale === 'ru' ? 'Контроль FM' : 'FM control';
  const first = fullSweep(1, [alarmEvent({ rule })]);
  const second = fullSweep(2, [priorityEvent()]);
  const state = {
    sweeps: [first, second],
    rows: [
      journalRow(1, first, [guardEvent()], 'zs407.guard'),
      journalRow(2, first, [alarmEvent({ rule })]),
      journalRow(3, second, [priorityEvent()]),
    ],
    writes: [] as { path: string; body: any }[],
  };
  await page.route('**/api/v1/health', async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    body.data.last_event_id = state.rows.length;
    await route.fulfill({ response, json: body });
  });
  await page.route('**/api/v1/events/history*', (route) =>
    route.fulfill({ json: envelope(historyPage(state.rows, route.request().url())) }),
  );
  await page.route(/\/api\/v1\/sessions(?:\/|\?|$)/, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().method() !== 'GET') {
      const body = route.request().postDataJSON();
      state.writes.push({ path, body });
      if (path === '/api/v1/sessions')
        return route.fulfill({
          json: envelope({
            ...prioritySession,
            ...body,
            id: 'zs-new',
            state: 'draft',
            streams: [{ ...prioritySession.streams[0], ...body.streams[0], id: 'zs-stream' }],
          }),
        });
      return route.fulfill({ json: envelope({}) });
    }
    if (path === '/api/v1/sessions') {
      const response = await route.fetch();
      const body = await response.json();
      body.data.push(prioritySession);
      return route.fulfill({ response, json: body });
    }
    if (!path.startsWith('/api/v1/sessions/zs-')) return route.continue();
    if (path.endsWith('/sweeps')) return route.fulfill({ json: envelope(state.sweeps) });
    const sweep = state.sweeps.find((s) => path.endsWith('/sweeps/' + s.id));
    if (sweep) return route.fulfill({ json: envelope(sweep) });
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
    return route.fulfill({ json: envelope(path.endsWith('/zs-detail') ? prioritySession : []) });
  });
  return state;
}

// The page keeps polling through these routes. Let in-flight handlers finish
// before teardown disposes of the responses they fetched.
test.afterEach(async ({ page }) => {
  await page.unrouteAll({ behavior: 'wait' });
});

test('ZS407 alerts, priority check and journal', async ({ page }) => {
  const state = await mockCore(page, 'en');
  await openDesk(page);
  const opener = page.getByRole('button', { name: /ZS407 · open session/ });
  await expect(opener).toContainText('unreviewed: 2');
  await opener.click();
  const dialog = page.getByRole('dialog');
  const alerts = dialog.getByTestId('zs407-alerts');
  await expect(alerts.getByTestId('zs407-alert').first()).toContainText('FM control');
  await expect(dialog.getByTestId('zs407-priority-summary')).toContainText('Above threshold');

  await alerts.getByRole('button', { name: 'Sound' }).click();
  await expect(alerts.getByRole('button', { name: 'Sound' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await alerts.getByRole('button', { name: 'System notifications' }).click();
  await expect(alerts.getByRole('button', { name: 'System notifications' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await alerts.getByRole('button', { name: 'Acknowledge all' }).click();
  await expect(alerts).not.toContainText('unreviewed');

  // A new alert arrives while the dialog is closed.
  await dialog.getByRole('button', { name: 'Close', exact: true }).last().click();
  const third = fullSweep(3);
  state.sweeps.push(third);
  state.rows.push(journalRow(4, third, [alarmEvent({ id: 'w0-8-159', rule: 'Second rule' })]));
  await expect(opener).toContainText('unreviewed: 1');
  const notices = await page.evaluate(() => (window as any).zsNotices as string[]);
  expect(notices).toHaveLength(1);
  expect(notices[0]).toContain('Alarm');
  expect(notices[0]).not.toContain('Second rule');

  await opener.click();
  await alerts.getByRole('button', { name: 'Acknowledge', exact: true }).click();
  await expect(alerts).not.toContainText('unreviewed');

  const journal = dialog.getByTestId('zs407-journal');
  await expect(journal.getByTestId('zs407-entry')).toHaveCount(3);
  await journal.getByTestId('zs407-entry').nth(1).getByRole('button').click();
  await expect(journal.getByTestId('zs407-guard-evidence')).toContainText('Priority check');
  await expect(journal.getByTestId('zs407-guard-sample')).toContainText('-70 dBm');
  await journal.getByRole('combobox').selectOption('guard');
  await expect(journal.getByTestId('zs407-entry')).toHaveCount(1);
  await journal.getByRole('button', { name: 'Open sweep' }).click();
  await expect(journal.getByTestId('zs407-guard-sample')).toContainText('-60 dBm');

  await page.setViewportSize({ width: 390, height: 844 });
  for (const id of ['zs407-alerts', 'zs407-priority', 'zs407-journal'])
    expect(
      await dialog.getByTestId(id).evaluate((e) => e.scrollWidth - e.clientWidth),
    ).toBeLessThanOrEqual(1);
  await page.setViewportSize({ width: 1440, height: 1000 });
  expect(state.writes).toEqual([]);

  await dialog.getByLabel('Receive session').selectOption('');
  await dialog.getByRole('button', { name: 'Spectrum Guard Wizard (up to 6 GHz)' }).click();
  const field = dialog.getByLabel('Priority frequency (MHz, optional)');
  await expect(field).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Full band 0.1–6000 MHz (Ultra)' }).click();
  await dialog.getByLabel('tinySA serial port').fill('COM9');
  await field.fill('7000');
  await expect(dialog.getByText('Enter a frequency from 0.1 to 6000 MHz.')).toBeVisible();
  await field.fill('100');
  await expect(dialog.getByTestId('zs407-priority-point')).toContainText('100,298,330 Hz');
  await dialog.getByRole('button', { name: 'Start training & guard' }).click();
  await expect.poll(() => state.writes.length).toBe(3);
  expect(state.writes[0].body.streams[0].settings.zs407_monitor.priority_hz).toBe(100_000_000);
});

test('ZS407 guard in Russian', async ({ page }) => {
  await mockCore(page, 'ru');
  await page.setViewportSize({ width: 1440, height: 1500 });
  await openDesk(page);
  await page.getByRole('button', { name: /не просмотрено: 2/ }).click();
  const alerts = page.getByTestId('zs407-alerts');
  await expect(alerts).toContainText('Тревоги охраны');
  await alerts.getByRole('button', { name: 'Открыть замер' }).first().click();
  await expect(alerts.getByTestId('zs407-guard-sample')).toBeVisible();
  await expect(page.getByTestId('zs407-priority-summary')).toContainText('Выше порога');
  await alerts.evaluate((e) => e.scrollIntoView());
  if (process.env.ZS407_SCREENSHOT) await page.screenshot({ path: process.env.ZS407_SCREENSHOT });
});
