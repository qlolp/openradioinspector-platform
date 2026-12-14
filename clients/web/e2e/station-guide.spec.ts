import { expect, test } from '@playwright/test';
import { openDesk } from './helpers';

test('quick start follows project selection without starting reception, and Pro is local', async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem('ori-modern-locale', 'en'));
  await openDesk(page);
  const project = page.getByTestId('project-select');
  await project.selectOption({ label: 'North laboratory' });
  const arm = page.getByRole('button', { name: 'Arm guard', exact: true });
  await expect(arm).toBeEnabled();
  const writes: string[] = [];
  page.on('request', (request) => {
    if (request.method() !== 'GET' && request.url().includes('/monitoring-projects/'))
      writes.push(request.url());
  });
  await page.getByRole('button', { name: 'Quick start', exact: true }).click();
  const guide = page.getByTestId('station-guide');
  await expect(guide).toBeVisible();
  await page.getByRole('button', { name: 'Pause display', exact: true }).click();
  await expect(page.getByTestId('sweep-display-state')).toHaveText('Display paused');
  await guide.getByRole('button', { name: 'Continue viewing' }).click();
  await expect(page.getByTestId('sweep-display-state')).not.toHaveText('Display paused');
  await page.getByRole('button', { name: 'Pause display', exact: true }).click();
  await project.selectOption('');
  await expect(page.getByRole('button', { name: 'Pause display', exact: true })).toBeVisible();
  await guide.getByRole('button', { name: 'Choose project' }).click();
  await expect(project).toBeFocused();
  await page.getByTestId('locale-select').selectOption('ru');
  await expect(guide).toContainText('Выберите существующий проект');
  await page.getByRole('button', { name: 'Профи', exact: true }).click();
  await expect(guide).toHaveCount(0);
  expect(await page.evaluate(() => localStorage.getItem('ori-modern-station-mode'))).toBe('pro');
  expect(writes).toEqual([]);
});
