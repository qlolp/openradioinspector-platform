import { expect, test } from './drained-routes';
import { openDesk } from './helpers';

test('prepares a separate three-instrument session, reopens it, and reads an exact source from its cursor', async ({
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem('ori-modern-locale', 'en'));
  const envelope = (data: unknown) => ({
    contract: 'openradioinspector-platform',
    contract_version: 1,
    data,
  });
  await page.route('**/api/v1/capabilities', async (route) => {
    const response = await route.fetch(),
      { data } = await response.json();
    Object.assign(data.features, {
      three_source_duty: true,
      duty_evidence: true,
      explicit_serial_adapters: true,
      rf_explorer_normal_selection: true,
      rf_explorer_3g_spectrum: true,
      rf_explorer_10khz_survey: true,
    });
    await route.fulfill({ response, json: envelope(data) });
  });
  const writes: string[] = [];
  page.on('request', (request) => {
    if (request.method() === 'POST') writes.push(new URL(request.url()).pathname);
  });
  const at = '2026-11-20T12:00:01.000000Z',
    interval = { started_at: '2026-11-20T12:00:00.000000Z', ended_at: at };
  const sid = 'three-study';
  const source = (stream: string) => ({
    id: 'sample-' + stream,
    session_id: sid,
    stream_id: stream,
    interval,
    frequencies_hz: [100000000, 100010000],
    levels: [-90, -50.5],
    level_unit: 'dBm',
    settings: { rbw_hz: 10000 },
  });
  const archive = (stream: string) => {
    const center = source(stream);
    return Array.from({ length: 65 }, (_, i) => {
      if (i === 24) return center;
      const end = new Date(Date.parse(at) + (i - 24) * 2000).toISOString();
      return {
        ...center,
        id: 'row-' + stream + '-' + i,
        interval: { started_at: end, ended_at: end },
      };
    });
  };
  const pinnedDetails: string[] = [];
  let recording = false;
  let deferral = 'deferred_acquisition_pressure';
  let session:
    | {
        id: string;
        name: string;
        state: string;
        streams: { id: string; device: string; role: string; level_unit: string }[];
        metadata: Record<string, unknown>;
      }
    | undefined;
  await page.route('**/api/v1/sessions', async (route) => {
    if (route.request().method() === 'POST') {
      const body = route.request().postDataJSON();
      session = {
        ...body,
        id: sid,
        state: 'draft',
        created_at: at,
        started_at: null,
        ended_at: null,
        streams: body.streams.map((s: object, i: number) => ({
          ...s,
          id: 's' + i,
          session_id: sid,
        })),
      };
      return route.fulfill({ json: envelope(session) });
    }
    const response = await route.fetch(),
      { data } = await response.json();
    return route.fulfill({ response, json: envelope(session ? [session, ...data] : data) });
  });
  await page.route('**/api/v1/sessions/three-study/**', async (route) => {
    const url = new URL(route.request().url()),
      path = url.pathname;
    if (path.endsWith('/duty-evidence')) {
      const frequency = Number(url.searchParams.get('frequency_hz') ?? 100010000);
      const deferred = recording && !url.searchParams.has('at');
      return route.fulfill({
        json: envelope({
          schema_version: 1,
          session_id: sid,
          plan: 'crosscheck',
          as_of: at,
          frequency_hz: frequency,
          classification: deferred ? 'observed' : 'candidate',
          ...(deferred && {
            evidence_source: 'live_committed_heads',
            analysis_state: deferral,
          }),
          alert: false,
          sources: session!.streams.map((s, i) => ({
            stream_id: s.id,
            device: s.device,
            role: s.role,
            level_unit: s.level_unit,
            source_kind: i === 2 ? 'observation' : 'sweep',
            source_id: i === 2 ? null : 'sample-' + s.id,
            source_href:
              i === 2
                ? null
                : '/api/v1/sessions/' +
                  sid +
                  '/streams/' +
                  s.id +
                  '/duty-source/sweep/sample-' +
                  s.id,
            interval: i === 2 ? null : interval,
            frequency_hz: i === 2 ? null : frequency,
            level: i === 2 ? null : -50.5,
            coverage: i === 2 ? 'missing' : 'measured',
            quality: [deferred ? 'stale' : 'candidate', 'measured', 'missing'][i],
            baseline_p95_dbm: deferred || i === 2 ? null : -84,
            mad_db: deferred || i === 2 ? null : 2,
            excess_db: deferred || i === 2 ? null : 33.5,
            age_seconds: i === 2 ? null : 0,
            rbw_hz: i === 2 ? null : 10000,
            step_hz: i === 2 ? null : 10000,
            bin_index: i === 2 ? null : 1,
            candidate: !deferred && i === 0,
          })),
        }),
      });
    }
    const workers = () =>
      session!.streams.map((s) => ({
        stream_id: s.id,
        session_id: sid,
        device: s.device,
        alive: recording,
        last_error: recording && s.id === 's0' ? 'Previous read timed out' : null,
        state: recording ? 'running' : 'idle',
        measurements: 0,
        current: recording
          ? {
              acquisition:
                s.id === 's0'
                  ? {
                      phase: 'poll',
                      phase_elapsed_seconds: 31.25,
                      last_commit_age_seconds: 47.5,
                      freshness: 'stale',
                    }
                  : {
                      phase: 'commit',
                      phase_elapsed_seconds: 0.5,
                      last_commit_age_seconds: 1.25,
                      freshness: 'fresh',
                    },
            }
          : {},
      }));
    if (path.endsWith('/workers')) return route.fulfill({ json: envelope(workers()) });
    if (route.request().method() === 'POST') {
      if (path.endsWith('/workers/start')) recording = true;
      else if (path.endsWith('/workers/stop')) recording = false;
      else if (path.endsWith('/start')) session!.state = 'running';
      else if (path.endsWith('/stop')) session!.state = 'stopped';
      else return route.abort();
      return route.fulfill({ json: envelope(path.includes('/workers/') ? workers() : session) });
    }
    if (path.endsWith('/sweep-summaries')) {
      const stream = url.searchParams.get('stream_id')!;
      const upper = url.searchParams.get('end');
      expect(upper).toBe('2026-11-20T12:00:01.000001Z');
      const eligible = archive(stream)
        .filter((s) => Date.parse(s.interval.started_at) <= Date.parse(at))
        .reverse()
        .slice(0, 24);
      return route.fulfill({
        json: envelope({
          items: eligible.map((s) => ({ ...s, point_count: s.levels.length })),
          next_cursor: null,
        }),
      });
    }
    if (path.endsWith('/sweeps'))
      return route.fulfill({
        json: envelope(archive(url.searchParams.get('stream_id')!).slice(-24)),
      });
    if (path.includes('/duty-source/sweep/')) {
      const stream = path.split('/')[6],
        id = decodeURIComponent(path.split('/').at(-1)!);
      const raw = archive(stream).find((s) => s.id === id);
      if (!raw) return route.abort();
      if (id.startsWith('row-')) pinnedDetails.push(id);
      return route.fulfill({ json: envelope(raw) });
    }
    return route.abort();
  });
  await openDesk(page);
  await page.getByTestId('project-select').selectOption({ label: 'North laboratory' });
  const project = await page.getByTestId('project-select').inputValue();
  await page.getByRole('button', { name: 'Three-instrument desk' }).click();
  await page.getByRole('button', { name: 'Prepare three instruments' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Session name').fill('Three originals');
  await dialog.getByLabel('tinySA serial port').fill('COM4');
  await dialog.getByLabel('RF Explorer serial port').fill('COM5');
  await dialog.getByLabel('AR-DV1 serial port').fill('COM6');
  await dialog.getByRole('button', { name: 'Review session' }).click();
  await dialog.getByRole('button', { name: 'Create session' }).click();
  await expect(page.getByLabel('Three-instrument session')).toHaveValue(sid);
  expect(session?.streams).toEqual(
    expect.arrayContaining([
      expect.objectContaining({
        settings: expect.objectContaining({ adapter: 'rf-explorer-3g-serial', detector: 'normal' }),
      }),
    ]),
  );
  await expect(page.getByRole('heading', { name: 'Recent review queue' })).toBeVisible();
  await expect(page.locator('.spectrum-plot [data-cursor-hz="100010000"]')).toBeVisible();
  await expect(page.locator('.waterfall [data-cursor-hz="100010000"]')).toBeVisible();
  await page.getByRole('button', { name: 'Open original · tinySA Ultra' }).click();
  await expect(page.getByRole('dialog').locator('pre')).toContainText('sample-s0');
  await page.keyboard.press('Escape');
  // Forty newer archived sweeps make the unfiltered latest page entirely irrelevant here.
  await page.getByLabel('Cursor UTC').fill(at);
  await page.getByLabel('Cursor frequency (Hz)').fill('100010000');
  await page.getByRole('button', { name: 'Apply cursor' }).click();
  await expect(
    page.getByRole('img', { name: 'Waterfall, 24 committed rows, newest at top' }),
  ).toBeVisible();
  await page.getByText('Select a waterfall row', { exact: true }).click();
  const list = page.locator('.duty-rows li');
  await expect(list).toHaveCount(24);
  await expect(list.first()).toContainText('12:00:01.000000 UTC');
  await expect(list.last()).toContainText('11:59:15.000000 UTC');
  expect([...new Set(pinnedDetails)]).toHaveLength(23);

  await page.getByRole('button', { name: 'Monitoring', exact: true }).click();
  await expect(page.getByTestId('project-select')).toHaveValue(project);
  await page.getByRole('button', { name: 'Three-instrument desk' }).click();
  await expect(page.getByLabel('Three-instrument session')).toHaveValue(sid);
  expect(writes.filter((p) => !p.includes('/security/'))).toEqual(['/api/v1/sessions']);
  await page.getByRole('button', { name: 'Start session', exact: true }).click();
  await page.getByRole('button', { name: 'Start recording', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Baseline analysis deferred' })).toBeVisible();
  await expect(page.locator('.duty-queue strong')).toHaveText('Candidate assessment pending');
  const tiny = page
    .locator('.duty-source')
    .filter({ has: page.getByRole('heading', { name: 'tinySA Ultra', exact: true }) });
  await expect(tiny).toContainText('Instrument fault');
  await expect(tiny).toContainText('Waiting for instrument response');
  await expect(
    page
      .locator('.duty-source')
      .filter({ has: page.getByRole('heading', { name: 'RF Explorer 3G Combo', exact: true }) }),
  ).toContainText('Saving measurement');
  await expect(tiny).toContainText('31.3 s');
  await expect(tiny).toContainText('Last commit · stale · 47.5 s');
  await page
    .getByRole('button', { name: 'Open original · RF Explorer 3G Combo', exact: true })
    .click();
  await expect(page.getByRole('dialog').locator('pre')).toContainText('sample-s1');
  await page.keyboard.press('Escape');
  deferral = 'deferred_analysis_busy';
  const pending = page.getByRole('status').filter({ hasText: 'Baseline analysis deferred' });
  await expect(pending).toContainText('The analysis service is busy.');
  await expect(pending).toContainText('latest committed originals');
  await expect(pending).not.toContainText('Acquisition is busy');
  await expect(page.locator('.duty-queue strong')).toHaveText('Candidate assessment pending');
  await expect(page.locator('.duty-source')).toHaveCount(3);
  await expect(tiny).not.toContainText('Baseline P95');
  await page.getByRole('button', { name: 'Open original · tinySA Ultra', exact: true }).click();
  const original = page.getByRole('dialog').locator('pre');
  await expect(original).toContainText('sample-s0');
  expect(JSON.parse((await original.textContent())!)).toMatchObject({
    session_id: sid,
    stream_id: 's0',
    id: 'sample-s0',
    level_unit: 'dBm',
  });
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: 'Stop recording', exact: true }).click();
  await page.getByRole('button', { name: 'Finish session', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Start recording', exact: true })).toHaveCount(0);
  expect(writes.filter((p) => !p.includes('/security/'))).toEqual([
    '/api/v1/sessions',
    ...['/start', '/workers/start', '/workers/stop', '/stop'].map(
      (action) => '/api/v1/sessions/' + sid + action,
    ),
  ]);
});

test('paired reader can switch from RF archive to three-instrument evidence without worker or project access', async ({
  page,
  baseURL,
}) => {
  const origin = 'https://study-reader.synthetic.invalid',
    denied: string[] = [];
  await page.addInitScript(() => localStorage.setItem('ori-modern-locale', 'en'));
  const wrap = (data: unknown) => ({
    contract: 'openradioinspector-platform',
    contract_version: 1,
    data,
  });
  await page.route(origin + '/**', async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (!path.startsWith('/api/'))
      return route.fulfill({
        response: await route.fetch({ url: new URL(path + url.search, baseURL).toString() }),
      });
    if (path.endsWith('/security/status'))
      return route.fulfill({
        json: wrap({ mode: 'lan_tls', access_scope: 'reader', pairing_required: false }),
      });
    if (path.endsWith('/capabilities'))
      return route.fulfill({
        json: wrap({
          features: {
            three_source_duty: true,
            duty_evidence: true,
            rf_explorer_3g_spectrum: true,
            rf_explorer_10khz_survey: true,
            explicit_serial_adapters: true,
          },
        }),
      });
    if (path.endsWith('/health'))
      return route.fulfill({ json: wrap({ status: 'ok', last_event_id: 0 }) });
    if (path.endsWith('/sessions')) return route.fulfill({ json: wrap([]) });
    if (path.endsWith('/events'))
      return route.fulfill({ contentType: 'text/event-stream', body: ': heartbeat\n\n' });
    denied.push(path);
    return route.abort();
  });
  await page.goto(origin + '/modern/');
  await page.getByRole('button', { name: 'Three-instrument desk' }).click();
  await expect(page.getByRole('heading', { name: 'Three-instrument desk' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Prepare three instruments' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Monitoring', exact: true })).toHaveCount(0);
  await page.getByRole('button', { name: 'RF Explorer', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Three-instrument desk' })).toHaveCount(0);
  expect(denied).toEqual([]);
});
