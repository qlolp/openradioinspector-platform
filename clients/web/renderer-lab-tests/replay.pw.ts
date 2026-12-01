import { expect, test, type Page } from '@playwright/test';
async function run(page: Page, kind: string) {
  await page.locator('#kind').selectOption(kind);
  await page.getByRole('button', { name: 'Run replay' }).click();
  await expect(page.getByRole('status')).toContainText('Replay complete', { timeout: 20000 });
  const result = JSON.parse((await page.locator('#report').textContent())!);
  expect(result.mismatchedBytes).toBe(0);
  expect(result.idsMatch).toBe(true);
  expect(result.samples).toBe(60);
  await expect(page.locator('#chart')).toHaveAttribute('data-sweep-id', 'trial-71');
  return result;
}
test('replay and read back each renderer on full and panned/resized bands', async ({
  page,
}, info) => {
  const external: string[] = [];
  page.context().on('request', (request) => {
    const url = new URL(request.url());
    if (url.hostname !== '127.0.0.1' || url.pathname.startsWith('/api/')) external.push(url.href);
  });
  await page.goto('renderer-lab.html');
  const reports = [];
  for (const view of ['full', 'pan']) {
    await page.locator('#view').selectOption(view);
    await page.locator('#width').selectOption(view === 'full' ? '1024' : '512');
    for (const kind of ['Current renderer', 'Worker OffscreenCanvas', 'WebGPU']) {
      const result = await run(page, kind);
      if (kind === 'Worker OffscreenCanvas') expect(result.actual).toBe(kind);
      if (
        kind === 'WebGPU' &&
        (await page.evaluate(async () => !!(await navigator.gpu?.requestAdapter())))
      )
        expect(result.actual).toContain(kind);
      reports.push(result);
    }
  }
  expect(external).toEqual([]);
  console.log(JSON.stringify(reports));
  await info.attach('trial-results', {
    body: JSON.stringify(reports, null, 2),
    contentType: 'application/json',
  });
});
test('recovers from worker startup failure and unavailable WebGPU', async ({ page }) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'gpu', { value: undefined });
    HTMLCanvasElement.prototype.transferControlToOffscreen = () => {
      throw Error('test worker unavailable');
    };
  });
  await page.goto('renderer-lab.html');
  for (const kind of ['Worker OffscreenCanvas', 'WebGPU']) {
    const result = await run(page, kind);
    expect(result.recovery).toContain('unavailable');
    expect(result.actual).toMatch(/Canvas|WebGL2/);
  }
});

test('reprojects committed history after zoom and resize without advancing the source', async ({
  page,
}) => {
  await page.goto('renderer-lab.html');
  await run(page, 'Worker OffscreenCanvas');
  for (const [control, value] of [
    ['#view', 'zoom'],
    ['#view', 'pan'],
    ['#width', '512'],
  ]) {
    await page.selectOption(control, value);
    await expect(page.getByRole('status')).toContainText('View updated');
    const result = JSON.parse((await page.locator('#report').textContent())!);
    expect(result.samples).toBe(0);
    expect(result.mismatchedBytes).toBe(0);
    expect(result.newestId).toBe('trial-71');
    expect(result.idsMatch).toBe(true);
  }
});

test('retains the brief peak after a live worker error or GPU device loss', async ({ page }) => {
  await page.addInitScript(() => {
    const post = Worker.prototype.postMessage;
    Worker.prototype.postMessage = function (msg, ...rest) {
      if (msg.rows?.[0]?.id === 'trial-20') {
        this.dispatchEvent(new ErrorEvent('error', { message: 'injected worker fault' }));
        return;
      }
      return Reflect.apply(post, this, [msg, ...rest]);
    };
    if (typeof GPUAdapter !== 'undefined') {
      const acquire = GPUAdapter.prototype.requestDevice;
      GPUAdapter.prototype.requestDevice = async function (...args) {
        const device = await acquire.apply(this, args);
        const observer = new MutationObserver(() => {
          if (document.querySelector('#chart')?.getAttribute('data-sweep-id') === 'trial-20') {
            observer.disconnect();
            device.destroy();
          }
        });
        observer.observe(document.querySelector('#chart')!, {
          attributes: true,
          attributeFilter: ['data-sweep-id'],
        });
        return device;
      };
    }
  });
  await page.goto('renderer-lab.html');
  for (const kind of ['Worker OffscreenCanvas', 'WebGPU']) {
    if (
      kind === 'WebGPU' &&
      !(await page.evaluate(async () => !!(await navigator.gpu?.requestAdapter())))
    )
      continue;
    const result = await run(page, kind);
    expect(result.actual).toMatch(/Canvas|WebGL2/);
    expect(result.recovery).toMatch(kind === 'WebGPU' ? /lost|destroy/i : /injected worker fault/);
  }
});

test('restores visible source after the current renderer loses its context', async ({ page }) => {
  await page.goto('renderer-lab.html');
  await run(page, 'Current renderer');
  await page
    .locator('#chart canvas')
    .first()
    .evaluate((canvas) => {
      const gl = (canvas as HTMLCanvasElement).getContext('webgl2')!;
      gl.getExtension('WEBGL_lose_context')!.loseContext();
    });
  await expect(page.getByRole('status')).toContainText('WebGL context lost');
  await expect(page.locator('#chart')).toHaveAttribute('data-sweep-id', 'trial-71');
  await expect(page.locator('#chart canvas:visible')).toHaveCount(1);
});
