import { expect, test } from '@playwright/test';
import { openDesk } from './helpers';

test('operator queues a candidate, runs the investigation and toggles automation', async ({
  page,
  request,
}) => {
  test.setTimeout(60000);
  const post = async (path: string, data: unknown = {}) => {
    const response = await request.post('http://127.0.0.1:18771/api/v1' + path, { data });
    expect(response.ok(), await response.text()).toBe(true);
    return (await response.json()).data;
  };
  const session = await post('/sessions', {
    name: 'Investigation queue fixture',
    streams: [
      {
        device: 'tinySA Ultra',
        role: 'spectrum_analyzer',
        level_unit: 'dBm',
        port: 'sim://queue-analyzer',
        capabilities: ['sweep'],
        settings: {
          adapter: 'tinysa-sim',
          start_hz: 100000000,
          stop_hz: 101000000,
          points: 11,
          rbw_hz: 10000,
        },
      },
      {
        device: 'AR-DV1',
        role: 'receiver',
        level_unit: 's_meter_count',
        port: 'sim://queue-receiver',
        capabilities: ['tune'],
        settings: { adapter: 'ardv1-sim', frequency_hz: 100000000, mode: 'FM', period_s: 0.2 },
      },
    ],
  });
  const base = `/sessions/${session.id}`;
  await post(base + '/start');
  await post(`${base}/streams/${session.streams[1].id}/start`);
  try {
    await page.addInitScript(() => localStorage.setItem('ori-modern-locale', 'en'));
    await openDesk(page);
    await page.getByRole('button', { name: 'Research', exact: true }).click();
    const panel = page.getByRole('region', { name: 'Candidates, queue and automation' });
    const press = (name: string) => panel.getByRole('button', { name, exact: true }).click();
    await press('Open queue');
    await panel.getByLabel('Queue session').selectOption(session.id);

    await press('Add candidate');
    await panel.getByLabel('Frequency, Hz').fill('100500000');
    await panel.getByLabel('Peak level, dBm (optional)').fill('-42.5');
    await press('Save');
    const candidate = panel.locator('[data-candidate-id]');
    await expect(candidate).toContainText('-42.5 dBm');
    await press('Queue');
    await panel.getByLabel('Priority', { exact: true }).fill('5');
    await press('Queue');

    const job = panel.locator('[data-investigation-id]');
    await expect(job).toContainText('Priority: 5');
    await press('Suggest next');
    await expect(job).toContainText('Queued');
    await press('Confirm and tune');
    await expect(job).toContainText('Listening');
    await expect(async () => {
      await press('Complete');
      await expect(job).toContainText('Completed', { timeout: 1500 });
    }).toPass({ timeout: 15000 });
    await expect(candidate).toContainText('Resolved');

    const policy = panel.getByRole('article', { name: 'Automatic handoff' });
    await policy.getByLabel('Minimum priority').fill('7');
    await policy.getByRole('button', { name: 'Enable', exact: true }).click();
    await policy.getByRole('button', { name: 'Confirm enabling' }).click();
    await expect(policy.getByRole('button', { name: 'Disable' })).toBeVisible();
    await policy.getByRole('button', { name: 'Disable' }).click();
    await expect(policy.getByRole('button', { name: 'Enable', exact: true })).toBeVisible();
    await expect(policy.getByLabel('Minimum priority')).toHaveValue('7');
  } finally {
    await post(`${base}/streams/${session.streams[1].id}/stop`);
    await post(base + '/stop');
  }
});
