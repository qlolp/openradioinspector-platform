import './lab.css';
import { openEngine, type Engine, type Kind } from './engines';
import { fullBand, trialRows } from './fixture';
import { panRange, waterfallPixels, zoomRange } from '../spectrum-view';
import type { DisplaySweep } from '../types';

const element = <T extends HTMLElement>(selector: string) => document.querySelector<T>(selector)!;
const status = element('#status'),
  host = element('#chart'),
  source = element('#source'),
  report = element('#report');
const form = element<HTMLFormElement>('form');
const frames = trialRows();
const frame = () => new Promise<number>((resolve) => requestAnimationFrame(resolve));
function p95(samples: number[]) {
  const sorted = samples.toSorted((a, b) => a - b);
  return Number(sorted[Math.ceil(samples.length * 0.95) - 1].toFixed(3));
}
function lockControls(locked: boolean) {
  for (const control of form.querySelectorAll<HTMLButtonElement | HTMLSelectElement>(
    'button,select',
  ))
    control.disabled = locked;
}
let active: Engine | undefined,
  generation = 0;
async function replay(measure = true) {
  const run = ++generation;
  active?.dispose();
  active = undefined;
  const kind = element<HTMLSelectElement>('#kind').value as Kind;
  const view = element<HTMLSelectElement>('#view').value;
  const width = Number(element<HTMLSelectElement>('#width').value);
  const zoomed = zoomRange(fullBand, fullBand, 0.5);
  const band =
    view === 'full' ? fullBand : view === 'zoom' ? zoomed : panRange(zoomed, fullBand, 120000);
  const history: DisplaySweep[] = [];
  let error = '',
    recovered = false,
    newestId = '',
    busy = true,
    idsMatch = true;
  const failed = (why: string) => {
    if (run !== generation) return;
    error = why;
    if (!busy && !recovered) {
      lockControls(true);
      void recover()
        .then(() => {
          status.textContent = 'Recovered with ' + active!.mode + ' · ' + error;
          report.textContent = 'Replay again to measure after recovery.';
        })
        .catch(showError)
        .finally(() => lockControls(false));
    }
  };
  function caption() {
    const last = history.find((r) => r.id === newestId);
    source.textContent = last
      ? `${band.low}–${band.high} Hz · newest ${last.id} · ${last.interval.ended_at} UTC · ${history.length} rows · dBm`
      : 'Awaiting replay';
    host.dataset.sweepId = newestId;
  }
  async function recover() {
    recovered = true;
    active?.dispose();
    active = await openEngine('Current renderer', host, width, band, failed);
    newestId = await active.draw(history, history);
    caption();
  }
  function showError(e: unknown) {
    status.textContent = 'Replay failed · ' + String(e);
    report.textContent = '';
  }
  lockControls(true);
  status.textContent = (measure ? 'Replaying ' : 'Redrawing ') + kind;
  report.textContent = '';
  caption();
  try {
    try {
      active = await openEngine(kind, host, width, band, failed);
    } catch (e) {
      error = String(e);
      await recover();
    }
    const intervals: number[] = [],
      draws: number[] = [];
    if (!measure) {
      history.push(...frames);
      try {
        newestId = await active!.draw(history, history);
      } catch (e) {
        if (recovered) throw e;
        error = String(e);
        await recover();
      }
      idsMatch = newestId === history.at(-1)?.id;
      caption();
    }
    let lastFrame = await frame();
    for (const row of measure ? frames : []) {
      history.push(row);
      const start = performance.now();
      try {
        if (error && !recovered) await recover();
        else newestId = await active!.draw(history, [row]);
      } catch (e) {
        if (recovered) throw e;
        error = String(e);
        await recover();
      }
      const elapsed = performance.now() - start;
      idsMatch &&= newestId === row.id;
      caption();
      const next = await frame();
      if (history.length > 12) {
        draws.push(elapsed);
        intervals.push(next - lastFrame);
      }
      lastFrame = next;
    }
    if (error && !recovered) await recover();
    let actual: Uint8Array | Uint8ClampedArray;
    try {
      actual = await active!.pixels(history.length);
    } catch (e) {
      if (recovered) throw e;
      error = String(e);
      await recover();
      actual = await active!.pixels(history.length);
    }

    let mismatches = 0;
    for (const [age, row] of [...history].reverse().entries()) {
      const expected = waterfallPixels(row, width, band);
      for (let byte = 0; byte < expected.length; byte++)
        if (expected[byte] !== actual[age * width * 4 + byte]) mismatches++;
    }
    const result = {
      requested: kind,
      actual: active!.mode,
      graphicsIdentity: active!.graphicsIdentity,
      recovery: error || null,
      width,
      band,
      newestId,
      idsMatch,
      rows: history.length,
      bins: 4096,
      warmup: measure ? 12 : 0,
      samples: intervals.length,
      frameP95Ms: measure ? p95(intervals) : null,
      drawP95Ms: measure ? p95(draws) : null,
      checkedBytes: history.length * width * 4,
      mismatchedBytes: mismatches,
      browser: navigator.userAgent,
      secureContext: isSecureContext,
    };
    const tr = document.createElement('tr');
    for (const value of [
      kind,
      result.actual,
      result.frameP95Ms ?? '—',
      result.drawP95Ms ?? '—',
      mismatches || !idsMatch ? 'Failed' : 'Pass',
    ]) {
      const td = document.createElement('td');
      td.textContent = String(value);
      tr.append(td);
    }
    element('#results').prepend(tr);
    while (element('#results').children.length > 12) element('#results').lastElementChild?.remove();
    report.textContent = JSON.stringify(result, null, 2);
    status.textContent =
      (mismatches || !idsMatch
        ? 'Validation failed'
        : measure
          ? 'Replay complete'
          : 'View updated') +
      ' · ' +
      result.actual +
      (error ? ' · ' + error : '');
  } catch (e) {
    showError(e);
  } finally {
    busy = false;
    lockControls(false);
  }
}
for (const selector of ['#view', '#width'])
  element(selector).onchange = () => {
    if (active) void replay(false);
  };
form.onsubmit = (e) => {
  e.preventDefault();
  void replay();
};
