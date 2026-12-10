/* Production handlers, synthetic archive responses and adversarial transport timing. */
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const code = require('./webui_sweep_assets.cjs')(process.argv[2]);
const platformCode = fs.readFileSync(process.argv[3], 'utf8');
const copy = structuredClone;
function sweep(number = 4, count = 7, stream = 'tiny/1') {
  return { id: `source-${number}`, stream_id: stream, level_unit: 'dBm',
    interval: { started_at: `2026-11-08T12:30:${String(number).padStart(2, '0')}.000001+00:00`,
      ended_at: `2026-11-08T12:31:${String(number).padStart(2, '0')}.000002+00:00` },
    frequencies_hz: Array.from({ length: count }, (_, i) => 100 + i * 100), levels: Array(count).fill(-90 + number),
    settings: { rbw_hz: 1000, active: true, nested: { array: [1, 'known'] }, sequence: number,
      ...(number === 4 ? { measurement_qualification: { status: 'synthetic', reason: null, verified_through_hz: null } } : {}) } };
}
function sources(count = 7) { return [7, 2, 5, 1, 6, 3, 4].map(i => sweep(i, count)); }
function payload(all = sources(), anchor = 'source-4', before = 2, after = 2, session = 'session/1') {
  // Test oracle only: core owns the actual selection operation.
  const sorted = copy(all).sort((a, b) => a.interval.started_at === b.interval.started_at ?
    Buffer.compare(Buffer.from(a.id), Buffer.from(b.id)) : a.interval.started_at < b.interval.started_at ? -1 : 1);
  const pivot = sorted.findIndex(item => item.id === anchor), source = sorted[pivot];
  const available = { before: Math.min(before, pivot), after: Math.min(after, sorted.length - pivot - 1) };
  const missing = { before: before - available.before, after: after - available.after };
  return { session_id: session, stream_id: source.stream_id, anchor_id: anchor, order: 'started_at_then_id',
    requested: { before, after }, available, missing, complete: missing.before === 0 && missing.after === 0,
    points: source.levels.length, frequencies_hz: [...source.frequencies_hz], level_unit: 'dBm',
    items: sorted.slice(pivot - available.before, pivot + available.after + 1).map((item, i) => {
      const { id, interval, levels, level_unit, settings } = item;
      return { offset: i - available.before, id, interval, levels, level_unit, settings };
    }) };
}
function setup() {
  const dom = {}, events = {}, requests = [], timers = new Map(), drawing = [], downloads = [], blobs = [], revoked = [];
  let timerId = 0;
  const context2d = new Proxy({}, { get(target, key) { return target[key] || ((...args) => drawing.push([key, ...args])); },
    set(target, key, value) { target[key] = value; drawing.push([key, value]); return true; } });
  function element() {
    const result = { value: '', textContent: '', hidden: false, disabled: false, width: 960, height: 280, listeners: {}, children: [],
      addEventListener(event, fn) { this.listeners[event] = fn; }, replaceChildren(...items) { this.children = items; },
      setAttribute(name, value) { this[name] = value; }, click() { downloads.push(this.download); }, remove() {}, getContext() { return context2d; } };
    Object.defineProperty(result, 'innerHTML', { set() { throw new Error('Unsafe HTML rendering'); } });
    return result;
  }
  for (const name of ['anchor', 'before', 'after', 'run', 'clear', 'source', 'pinned', 'status', 'summary', 'items', 'selected', 'canvas', 'threshold', 'occupancy-run', 'occupancy', 'export', 'durations', 'intercept-run', 'intercept-export', 'intercept', 'conclusion-run', 'conclusion-export', 'conclusion', 'journal-from', 'journal-until', 'journal-gap', 'journal-run', 'journal-export', 'journal', 'period-run', 'period-export', 'period', 'dossier-frequency', 'dossier-run', 'dossier-export', 'dossier', 'baseline-from', 'baseline-until', 'baseline-increase', 'baseline-run', 'baseline-export', 'baseline']) dom[name] = element();
  dom.before.value = dom.after.value = '2'; dom.threshold.value = '-60'; dom.durations.value = '0.1, 0.5, 1, 5'; dom['dossier-frequency'].value = '100'; dom['baseline-increase'].value = '6';
  const window = { location: { origin: 'http://server-a' }, addEventListener(event, fn) { events[event] = fn; },
    setTimeout(fn, ms) { const id = ++timerId; timers.set(id, { fn, ms }); return id; }, clearTimeout(id) { timers.delete(id); } };
  const context = vm.createContext({ window, document: { body: { appendChild() {} }, getElementById(id) { return dom[id.replace('context-', '')]; }, createElement: element },
    Blob, URL: { createObjectURL(blob) { blobs.push(blob); return "blob:occupancy"; }, revokeObjectURL(url) { revoked.push(url); } },
    AbortController, TextDecoder, TextEncoder, fetch(url, options) { return new Promise((resolve, reject) => requests.push({ url, options, resolve, reject })); } });
  vm.runInContext(code, context);
  function update(sweeps = sources(), sessionId = 'session/1', streamId = 'tiny/1') { window.OpenRadioSweepContext.update({ sweeps, sessionId, streamId }); }
  function click(name) { return dom[name].listeners.click(); }
  function choose(id) { dom.anchor.value = id; dom.anchor.listeners.change(); }
  function respond(index, data = payload(), status = 200, envelope = {}) {
    const json = JSON.stringify({ contract: 'openradioinspector-platform', contract_version: 1, data, ...envelope },
      (_key, value) => typeof value === 'number' && !Number.isFinite(value) ? `__NONFINITE_${value}__` : value)
      .replace(/"__NONFINITE_Infinity__"/g, '1e999').replace(/"__NONFINITE_-Infinity__"/g, '-1e999').replace(/"__NONFINITE_NaN__"/g, 'NaN');
    const body = Buffer.from(json); requests[index].resolve(streamResponse([body], String(body.length), status));
  }
  return { dom, events, requests, timers, drawing, downloads, blobs, revoked, window, context, update, click, choose, respond };
}
function streamResponse(chunks, length = null, status = 200) {
  const state = { reads: 0, cancelled: 0, released: 0 };
  return { status, state, headers: { get: () => length }, body: { getReader: () => ({
    async read() { const value = chunks[state.reads++]; return value === undefined ? { done: true } : { done: false, value }; },
    cancel() { state.cancelled++; return Promise.resolve(); }, releaseLock() { state.released++; },
  }) } };
}
async function happyAndFrozen() {
  const app = setup(), all = sources(), anchor = all.at(-1); anchor.id = '<img onerror=alert(1)> /?&'; const frozen = copy(all);
  app.update([...all, sweep(8, 3, 'other'), { ...sweep(9), level_unit: 's_meter_count' }]);
  assert.equal(app.requests.length, 0); assert.equal(app.dom.anchor.children.length, 7);
  assert.equal(app.dom.anchor.value, anchor.id);
  const promise = app.click('run'); app.click('run');
  assert.equal(app.requests.length, 1, 'single flight'); assert.equal(app.dom.run.disabled, true);
  const url = new URL(app.requests[0].url, app.window.location.origin);
  assert.equal(url.pathname, '/api/v1/sessions/session%2F1/sweep-context'); assert.equal(url.search, '');
  assert.deepEqual(JSON.parse(app.requests[0].options.body), { sweep_id: anchor.id, before: 2, after: 2 });
  assert.equal(app.requests[0].options.method, 'POST'); assert.equal(app.requests[0].options.headers['Content-Type'], 'application/json');
  assert.equal(app.requests[0].options.cache, 'no-store');
  anchor.levels[0] = -100; anchor.settings.sequence = 99; anchor.settings.nested.array[0] = 999; anchor.interval.started_at = 'bad';
  app.respond(0, payload(frozen, anchor.id)); await promise;
  assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent); assert.equal(app.timers.size, 0);
  assert.match(app.dom.pinned.textContent, /04\.000001\+00:00/); assert.match(app.dom.pinned.textContent, /"sequence":4/);
  assert.match(app.dom.summary.textContent, /Полное окно: 5 свипов × 7 точек = 35/);
  assert.match(app.dom.summary.textContent, /Доступно до: 2, после: 2/); assert.match(app.dom.summary.textContent, /Недостаёт до: 0, после: 0/);
  assert.match(app.dom.status.textContent, /Автоматический захват N1\/N2 при обнаружении не реализован/);
  assert.equal(app.dom.items.children.length, 5); assert.equal(app.dom.items.children[2].children[0]['aria-pressed'], 'true');
  assert(app.dom.items.children[2].children[1].textContent.includes(anchor.id));
  for (const [index, number] of [[0, 2], [1, 3], [3, 5], [4, 6]]) {
    app.dom.items.children[index].children[0].listeners.click(); assert.match(app.dom.selected.textContent, new RegExp(`source-${number}`));
    assert.match(app.dom.selected.textContent, /контекст, не якорь/); assert.equal(app.dom.items.children[index].children[0]['aria-pressed'], 'true');
  }
  const summary = app.dom.summary.textContent, pinned = app.dom.pinned.textContent, selected = app.dom.selected.textContent;
  app.update([sweep(10), sweep(11)]);
  assert.equal(app.requests.length, 1); assert.equal(app.dom.summary.textContent, summary); assert.equal(app.dom.pinned.textContent, pinned);
  assert.equal(app.dom.selected.textContent, selected);
  app.update(sources()); app.choose('source-2'); const second = app.click('run'); app.respond(1, payload(sources(), 'source-2')); await second;
  assert.match(app.dom.summary.textContent, /Неполное окно архива: 4/); assert.match(app.dom.summary.textContent, /Недостаёт до: 1, после: 0/);
  app.update([...sources().reverse(), sweep(9)]); assert.equal(app.dom.anchor.value, 'source-2', 'poll preserves explicit older anchor');
  app.dom.before.value = '0'; app.dom.before.listeners.input(); assert.equal(app.dom.summary.textContent, '');
  assert.equal(app.dom.pinned.textContent, 'Якорь не закреплён.'); assert.equal(app.dom.items.children.length, 0);
  app.click('clear'); assert.equal(app.requests.length, 2);
}
async function inputBoundaries() {
  for (const value of ['', ' ', 'NaN', 'Infinity', '1e1', '1.0', '-1', '17', '0x10', 'false', '1,2']) for (const name of ['before', 'after']) {
    const app = setup(); app.update(); app.dom[name].value = value; await app.click('run');
    assert.equal(app.requests.length, 0, `${name}: ${value}`); assert.match(app.dom.status.textContent, /целые числа/);
  }
  for (const [before, after] of [[0, 0], [0, 16], [16, 0], [16, 16]]) {
    const app = setup(); app.update(); app.dom.before.value = String(before); app.dom.after.value = String(after);
    const p = app.click('run'); app.respond(0, payload(sources(), 'source-4', before, after)); await p;
    assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent);
  }
  const badSources = [s => s.id = '', s => s.id = ' ', s => s.id = '😀'.repeat(129), s => s.id = '\ud800', s => s.id = '\udc00',
    s => s.settings = {}, s => s.settings = { sequence: 1 }, s => s.settings = { measurement_qualification: null },
    s => s.settings.measurement_qualification = { reason: Infinity }, s => s.settings.rbw_hz = null, s => s.settings.nested.array[0] = null,
    s => s.settings.sequence = Infinity, s => s.frequencies_hz[0] = true, s => s.frequencies_hz[0] = -1, s => s.frequencies_hz[0] = 1.5,
    s => s.frequencies_hz[0] = Number.MAX_SAFE_INTEGER + 1, s => s.frequencies_hz[1] = 0, s => s.frequencies_hz.pop(),
    s => s.levels[0] = Infinity, s => s.levels[0] = true, s => s.interval = null,
    s => s.interval.started_at = '2026-02-30T00:00:00Z', s => s.interval.started_at += '\n', s => s.interval.started_at = '0000-01-01T00:00:00Z',
    s => s.interval.started_at = '2026-11-08T12:30:00.0000010Z', s => s.interval.started_at = '2026-11-08T12:30:00+01:00',
    s => s.interval.ended_at = '2026-11-08T12:29:59Z'];
  for (const mutate of badSources) {
    const app = setup(), source = sweep(); mutate(source); app.update([source]); await app.click('run');
    assert.equal(app.requests.length, 0, String(mutate)); assert.equal(app.dom.canvas.hidden, true);
  }
  for (const count of [0, 16385]) { const app = setup(); app.update([sweep(4, count)]); await app.click('run'); assert.equal(app.requests.length, 0); }
  for (const all of [[], [{ ...sweep(), level_unit: 's_meter_count' }], [sweep(4, 7, 'other')], [sweep(), sweep()],
    [{ ...sweep(), session_id: 'foreign' }], [{ ...sweep(), session_id: null }]]) {
    const app = setup(); app.update(all); await app.click('run'); assert.equal(app.requests.length, 0);
  }
  const app = setup(), source = sweep(); source.id = '😀'.repeat(128); source.settings.sequence = { nullable: [null] };
  app.update([source]); const p = app.click('run'); app.respond(0, payload([source], source.id)); await p;
  assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent);
  const long = setup(), session = 'session'.repeat(100), stream = 'stream'.repeat(100), scoped = { ...sweep(4, 7, stream), session_id: session };
  long.update([scoped], session, stream); const q = long.click('run'); long.respond(0, payload([scoped], scoped.id, 2, 2, session)); await q;
  assert.equal(long.dom.canvas.hidden, false, long.dom.status.textContent);
  const changed = setup(), original = { ...sweep(), session_id: 'session/1' }; changed.update([original]); original.session_id = 'foreign';
  await changed.click('run'); assert.equal(changed.requests.length, 0, 'mutation after update must not bypass scope validation');
}
async function corruptResponses() {
  const changes = [d => d.session_id = 'wrong', d => d.stream_id = 'wrong', d => d.anchor_id = 'wrong', d => d.order = 'arrival',
    d => d.level_unit = 'dB', d => d.points = true, d => d.points = 0, d => d.points = 16385, d => d.frequencies_hz.pop(),
    d => d.frequencies_hz[0] = true, d => d.frequencies_hz[0] = -1, d => d.frequencies_hz[0] = 100.5,
    d => d.frequencies_hz[0] = 9007199254740992, d => d.frequencies_hz[1] = 99, d => d.frequencies_hz[0] = 101,
    d => d.requested = null, d => d.requested.before = true, d => d.requested.after = 1, d => d.available = null,
    d => d.available.before = true, d => d.available.after = -1, d => d.available.after = 3, d => d.missing = null,
    d => d.missing.before = true, d => d.missing.after = 1, d => d.complete = 1, d => d.complete = false,
    d => d.items = null, d => d.items.pop(), d => d.items.push(copy(d.items[0])), d => d.items.reverse(), d => d.items[0] = null,
    d => d.items[0].offset = true, d => d.items[0].offset = -3, d => d.items[2].offset = 1,
    d => d.items[2].id = 'wrong', d => d.items[0].id = 'source-3', d => d.items[0].id = '\ud800', d => d.items[0].id = '😀'.repeat(129),
    d => d.items[0].level_unit = 's_meter_count', d => d.items[0].levels.pop(), d => d.items[0].levels[0] = true,
    d => d.items[0].levels[0] = Infinity, d => d.items[2].levels[0] = -100, d => d.items[2].settings.sequence = 99, d => delete d.items[2].settings.measurement_qualification,
    d => d.items[0].settings.nested.array[0] = true, d => d.items[0].settings.extra = 1, d => d.items[0].settings.rbw_hz = null,
    d => d.items[0].settings = {}, d => d.items[0].settings = { sequence: 1 }, d => d.items[0].settings.sequence = Infinity,
    d => d.items[0].interval = null, d => d.items[0].interval.started_at += '\n', d => d.items[0].interval.started_at = '2026-02-30T00:00:00Z',
    d => d.items[0].interval.started_at = '0000-11-08T12:30:00.000001Z', d => d.items[0].interval.started_at = '2026-11-08T12:30:00.0000010Z',
    d => d.items[0].interval.started_at = '2026-11-08T13:30:00.000001+01:00',
    d => d.items[2].interval.started_at = '2026-11-08T12:30:04.000002Z', d => d.items[2].interval.ended_at = '2026-11-08T12:31:04.000003Z',
    d => d.items[0].interval.started_at = '2026-11-08T12:32:00Z'];
  for (const change of changes) {
    const app = setup(); app.update(); const p = app.click('run'), data = payload(); change(data); app.respond(0, data); await p;
    assert.equal(app.dom.canvas.hidden, true, String(change)); assert.match(app.dom.status.textContent, /Контекст недоступен/, String(change));
    assert.equal(app.dom.summary.textContent, ''); assert.equal(app.dom.items.children.length, 0);
  }
  const app = setup(); app.update(); const p = app.click('run'), data = payload();
  data.items.forEach(item => { item.settings = Object.fromEntries(Object.entries(item.settings).reverse()); });
  data.items[2].interval.started_at = '2026-11-08T12:30:04.000001Z';
  data.items[0].settings.sequence = { nullable: [null] }; app.respond(0, data); await p;
  assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent);
}
async function exactOrder() {
  for (const ids of [['a', 'aa', 'b'], ['e\u0301', 'é', '😀'], ['\ue000', '𐀀', '😀']]) {
    const all = ids.map(id => ({ ...sweep(), id })), app = setup(); app.update(all); app.choose(ids[1]);
    const p = app.click('run'); app.respond(0, payload(all, ids[1])); await p;
    assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent);
    const bad = payload(all, ids[1]); [bad.items[0], bad.items[1]] = [bad.items[1], bad.items[0]];
    bad.items.forEach((item, i) => item.offset = i - 1);
    const q = app.click('run'); app.respond(1, bad); await q; assert.equal(app.dom.canvas.hidden, true);
  }
  const all = ['z', 'a', 'b'].map((id, i) => ({ ...sweep(), id, interval: {
    started_at: `2026-11-08T12:30:04.00000${i + 1}Z`, ended_at: '2026-11-08T12:30:05Z' } }));
  const app = setup(); app.update(all); app.choose('a'); const p = app.click('run'); app.respond(0, payload(all, 'a')); await p;
  assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent);
}
async function staleAndLifecycle() {
  for (const change of ['clear', 'anchor', 'before', 'after', 'scope', 'stream', 'server', 'offline', 'connection', 'pagehide', 'timeout']) {
    for (const outcome of ['success', 'error']) {
      const app = setup(); app.update(); const p = app.click('run');
      if (change === 'clear') app.click('clear');
      if (change === 'anchor') app.choose('source-2');
      if (['before', 'after'].includes(change)) { app.dom[change].value = '1'; app.dom[change].listeners.input(); }
      if (change === 'scope') app.update(sources(), 'other-session');
      if (change === 'stream') app.update(sources(), 'session/1', 'other-stream');
      if (change === 'server') { app.window.location.origin = 'http://server-b'; app.update(); }
      if (change === 'offline') app.events.offline();
      if (change === 'connection') app.window.OpenRadioSweepContext.setConnected(false);
      if (change === 'pagehide') app.events.pagehide();
      if (change === 'timeout') { const timer = [...app.timers.values()][0]; assert.equal(timer.ms, 8000); timer.fn(); }
      assert.equal(app.requests[0].options.signal.aborted, true, change);
      const before = app.dom.status.textContent;
      if (outcome === 'success') app.respond(0); else app.requests[0].reject(new Error('late failure'));
      await p; assert.equal(app.dom.status.textContent, before, change); assert.equal(app.dom.canvas.hidden, true);
      assert.equal(app.dom.pinned.textContent, 'Якорь не закреплён.');
      if (['offline', 'connection'].includes(change)) app.window.OpenRadioSweepContext.setConnected(true);
      if (change === 'pagehide') app.events.pageshow();
      assert.equal(app.requests.length, 1, 'recovery cannot autorun');
    }
  }
  const app = setup(); app.update(); const first = app.click('run'); app.click('clear'); const second = app.click('run');
  app.respond(1); await second; const text = app.dom.summary.textContent, status = app.dom.status.textContent;
  app.requests[0].reject(new Error('late previous error')); await first;
  assert.equal(app.dom.summary.textContent, text); assert.equal(app.dom.status.textContent, status);
  const staleButton = app.dom.items.children[0].children[0]; app.click('clear'); staleButton.listeners.click();
  assert.equal(app.dom.canvas.hidden, true, 'detached row cannot restore old result');
}
async function retainedAnchorReload() {
  const app = setup(), initial = sources(); app.update(initial); app.choose('source-4');
  let p = app.click('run'); app.respond(0); await p;
  const frozen = app.dom.pinned.textContent; app.update([sweep(8), sweep(9)]);
  assert.equal(app.dom.anchor.value, 'source-4'); assert.equal(app.dom.pinned.textContent, frozen);
  assert.equal(app.dom.anchor.children.length, 3); assert.match(app.dom.anchor.children.at(-1).textContent, /сохранённый выбор/);
  app.dom.after.value = '4'; app.dom.after.listeners.input(); assert.equal(app.dom.pinned.textContent, 'Якорь не закреплён.');
  p = app.click('run'); assert.deepEqual(JSON.parse(app.requests[1].options.body), { sweep_id: 'source-4', before: 2, after: 4 });
  app.respond(1, payload([...initial, sweep(8), sweep(9)], 'source-4', 2, 4)); await p;
  assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent); assert.equal(app.dom.items.children.length, 7);
  assert.equal(app.dom.pinned.textContent, frozen);
  app.update([]); app.click('clear'); p = app.click('run'); app.respond(2, payload(initial, 'source-4', 2, 4)); await p;
  assert.equal(app.dom.canvas.hidden, false); assert.match(app.dom.summary.textContent, /Недостаёт до: 0, после: 1/);
  app.window.OpenRadioSweepContext.setConnected(false); app.window.OpenRadioSweepContext.setConnected(true);
  assert.equal(app.dom.run.disabled, true, 'disconnect discards retained source outside current page');
  await app.click('run'); assert.equal(app.requests.length, 3);
}
async function bodiesAndStatuses() {
  for (const status of [201, 204, 206, 400, 404, 409, 413, 500]) {
    const app = setup(); app.update(); const p = app.click('run'); app.respond(0, payload(), status); await p;
    assert.equal(app.dom.canvas.hidden, true); assert.match(app.dom.status.textContent, /Контекст недоступен/); assert.equal(app.dom.run.disabled, false);
  }
  for (const status of [200, 201, 400, 404, 409, 413, 500]) for (const length of ['2000001', null, '1']) {
    const app = setup(); app.update(); const p = app.click('run');
    const response = streamResponse([Buffer.alloc(1000000, ' '), Buffer.alloc(1000001, ' ')], length, status);
    app.requests[0].resolve(response); await p; assert.equal(app.dom.canvas.hidden, true); assert.match(app.dom.status.textContent, /2 000 000 байт/);
    assert.equal(app.requests[0].options.signal.aborted, true); assert.equal(response.state.cancelled, 1);
    assert.equal(response.state.reads, length === '2000001' ? 0 : 2); assert.equal(response.state.released, 1);
  }
  const app = setup(); app.update(); let p = app.click('run');
  const json = Buffer.from(JSON.stringify({ contract: 'openradioinspector-platform', contract_version: 1, data: payload() }));
  app.requests[0].resolve(streamResponse([Buffer.alloc(2000000 - json.length, ' '), json], '2000000')); await p;
  assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent);
  for (const value of ['{', Buffer.from([0xff]), '\ufeff{}']) {
    p = app.click('run'); app.requests.at(-1).resolve(streamResponse([Buffer.from(value)])); await p; assert.equal(app.dom.canvas.hidden, true);
  }
  for (const replacement of ['"points":7,"points":7', '"points":7,"poin\\u0074s":7', '"extra":1e999,"points":7']) {
    p = app.click('run'); app.requests.at(-1).resolve(streamResponse([Buffer.from(json.toString().replace('"points":7', replacement))]));
    await p; assert.equal(app.dom.canvas.hidden, true, replacement);
  }
  for (const envelope of [{ contract: 'wrong' }, { contract_version: true }, { contract_version: 2 }, { data: null }]) {
    p = app.click('run'); app.respond(app.requests.length - 1, payload(), 200, envelope); await p; assert.equal(app.dom.canvas.hidden, true);
  }
  p = app.click('run'); app.requests.at(-1).reject(new Error('network failed')); await p; assert.match(app.dom.status.textContent, /network failed/);
  p = app.click('run'); app.requests.at(-1).resolve({ status: 200, body: null }); await p; assert.match(app.dom.status.textContent, /потоковый/);
  const late = setup(); late.update(); const running = late.click('run'); let finish, cancelled = 0;
  late.requests[0].resolve({ status: 200, body: { getReader: () => ({
    read: () => new Promise(resolve => finish = resolve), cancel() { cancelled++; return Promise.resolve(); }, releaseLock() {},
  }) } });
  await new Promise(resolve => setImmediate(resolve)); late.click('clear'); assert.equal(cancelled, 1);
  const before = late.dom.status.textContent; finish({ done: false, value: json }); await running;
  assert.equal(late.dom.status.textContent, before); assert.equal(late.dom.canvas.hidden, true);
}
async function fullDrawing() {
  for (const [itemCount, points] of [[1, 1], [1, 3], [8, 16384], [33, 3971]]) {
    const all = Array.from({ length: itemCount }, (_, i) => sweep(i + 1, points));
    if (itemCount === 1) { all[0].frequencies_hz.fill(100); all[0].levels = all[0].levels.map((_, i) => i % 2 ? -1e308 : 1e308); }
    const app = setup(); app.update(all); const pivot = Math.floor(itemCount / 2); app.choose(all[pivot].id);
    app.dom.before.value = String(pivot); app.dom.after.value = String(itemCount - pivot - 1);
    const p = app.click('run'); app.respond(0, payload(all, all[pivot].id, pivot, itemCount - pivot - 1)); await p;
    assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent); assert.equal(app.dom.items.children.length, itemCount);
    app.drawing.length = 0;
    app.dom.items.children.forEach(row => row.children[0].listeners.click());
    const coordinates = app.drawing.filter(row => ['moveTo', 'lineTo'].includes(row[0]));
    assert.equal(coordinates.length, itemCount * points, 'all bins for every selected spectrum, no truncation');
    assert(coordinates.every(row => row.slice(1).every(Number.isFinite)));
    assert.equal(app.drawing.filter(row => row[0] === 'fillRect' && row[3] === 4).length, itemCount, 'single/repeated-frequency marker');
  }
  const all = Array.from({ length: 9 }, (_, i) => sweep(i + 1, 16384)), app = setup(); app.update(all); app.choose('source-5');
  app.dom.before.value = app.dom.after.value = '4'; const p = app.click('run'); app.respond(0, payload(all, 'source-5', 4, 4)); await p;
  assert.equal(app.dom.canvas.hidden, true); assert.match(app.dom.status.textContent, /размер/);
}
async function platformIntegration() {
  const app = setup(); app.update(); const pending = app.click('run'), c = app.context;
  c.state = { sessionId: 'session/1', spectrumStreamId: 'tiny/1', sweeps: sources(), refreshRunning: false };
  c.dom = { sessionSelect: { value: 'different' }, spectrumStream: { value: 'other' }, health: {}, candidateForm: {reset() {}, dataset: {}}, candidateEditor: {} };
  c.storeSession = () => {}; c.closeHandoff = () => {}; c.refresh = () => assert(app.requests[0].options.signal.aborted);
  for (const name of ['updateComparison', 'changeSession', 'changeSpectrumStream']) {
    const start = platformCode.indexOf(`  function ${name}(`), end = platformCode.indexOf('\n  }', start) + 4;
    assert(start >= 0); vm.runInContext(platformCode.slice(start, end), c);
  }
  c.changeSession(); app.respond(0); await pending; assert.equal(app.dom.canvas.hidden, true);
  c.changeSpectrumStream(); assert.equal(app.requests.length, 1);
  const start = platformCode.indexOf('  async function refresh('), end = platformCode.indexOf('\n  }', start) + 4;
  c.renderSession = () => {}; c.renderAll = () => {}; c.reportError = () => {}; c.scheduleRefresh = () => {};
  c.performRefresh = async () => { throw new Error('disconnected'); }; vm.runInContext(platformCode.slice(start, end), c);
  app.update(); const second = app.click('run'); await c.refresh(); assert.equal(app.requests[1].options.signal.aborted, true);
  app.respond(1); await second; assert.equal(app.dom.run.disabled, true);
  c.performRefresh = async () => {}; await c.refresh(); assert.equal(app.dom.run.disabled, false); assert.equal(app.requests.length, 2);
  const handlers = {}; c.API_ROOT = '/api/v1'; c.encode = encodeURIComponent; c.EVENT_TYPES = [];
  c.setSseStatus = () => {}; c.EventSource = function () { this.addEventListener = (name, fn) => handlers[name] = fn; this.close = () => {}; };
  c.window.EventSource = c.EventSource;
  const eventStart = platformCode.indexOf('  function connectEvents('), eventEnd = platformCode.indexOf('\n  }', eventStart) + 4;
  vm.runInContext(platformCode.slice(eventStart, eventEnd), c); c.connectEvents();
  const third = app.click('run'); handlers.error(); assert.equal(app.requests[2].options.signal.aborted, true);
  app.respond(2); await third; assert.equal(app.dom.summary.textContent, ''); assert.equal(app.dom.run.disabled, true);
  await c.refresh(); assert.equal(app.dom.run.disabled, false); assert.equal(app.requests.length, 3);
}
async function httpSmoke(base) {
  const sourceResponse = await fetch(`${base}/api/v1/sessions/context-one/sweeps?stream_id=spectrum-one&limit=40`);
  assert.equal(sourceResponse.status, 200); const all = (await sourceResponse.json()).data;
  const app = setup(), calls = []; app.window.location.origin = base;
  app.context.fetch = (url, options) => { calls.push({ url, options }); return fetch(base + url, options); };
  app.update(all, 'context-one', 'spectrum-one'); app.choose('one-sweep-4'); assert.equal(calls.length, 0);
  await app.click('run'); assert.equal(calls.length, 1); assert.equal(app.dom.canvas.hidden, false, app.dom.status.textContent);
  assert.match(app.dom.pinned.textContent, /one-sweep-4/); assert.match(app.dom.pinned.textContent, /40\.000001/);
  assert.match(app.dom.summary.textContent, /5 свипов × 101 точек = 505/);
  assert.equal(app.dom.items.children.length, 5);
  app.drawing.length = 0;
  app.dom.items.children.forEach((row, index) => {
    assert.match(row.children[1].textContent, new RegExp(`one-sweep-${index + 2}`)); row.children[0].listeners.click();
    assert.match(app.dom.selected.textContent, new RegExp(`offset ${index - 2}`));
  });
  assert.equal(app.drawing.filter(row => ['moveTo', 'lineTo'].includes(row[0])).length, 505);
  const frozen = app.dom.summary.textContent, pinned = app.dom.pinned.textContent;
  app.update([], 'context-one', 'spectrum-one'); assert.equal(app.dom.summary.textContent, frozen); assert.equal(app.dom.pinned.textContent, pinned);
  app.update(all, 'context-one', 'spectrum-one'); app.choose('one-sweep-1'); await app.click('run');
  assert.match(app.dom.summary.textContent, /Недостаёт до: 2, после: 0/); assert.equal(calls.length, 2);
  app.dom.after.value = '0'; app.dom.after.listeners.input(); assert.equal(app.dom.canvas.hidden, true);
  await app.click('run'); assert.equal(calls.length, 3); assert.equal(app.dom.items.children.length, 1);
  app.dom.before.value = app.dom.after.value = '2'; app.dom.threshold.value = '-90';
  app.choose('one-sweep-4'); await app.click('occupancy-run');
  assert.equal(calls.length, 4); assert.match(calls[3].url, /sweep-occupancy$/);
  assert.match(app.dom.occupancy.textContent, /Порог: > -90 dBm · 5 свипов/);
  assert.match(app.dom.occupancy.textContent, /Разрывы: 4,/);
  assert.match(app.dom.occupancy.textContent, /5\/5 · 100.0%/);
  assert.match(app.dom.occupancy.textContent, /20 из 101/);
  app.click('export');
  const artifact = JSON.parse(await app.blobs[0].text());
  assert.equal(artifact.data.items.length, 5); assert.equal(artifact.data.points, 101);
  assert.equal(artifact.data.occupancy.threshold_dbm, -90);
  console.log('Web HTTP occupancy smoke passed: exact sources, sample fractions, acquisition gaps');
  app.dom.durations.value = '0.125, 1, 5';
  await app.click('intercept-run');
  assert.equal(calls.length, 5); assert.match(calls[4].url, /sweep-intercept$/);
  assert.match(app.dom.intercept.textContent, /Циклов: 4 · время циклов: 40 с/);
  assert.match(app.dom.intercept.textContent, /Вероятность обнаружения: unknown/);
  app.click('intercept-export');
  const interceptArtifact = JSON.parse(await app.blobs[1].text());
  assert.equal(interceptArtifact.format, 'openradioinspector-sweep-intercept');
  assert.deepEqual(interceptArtifact.data.durations_seconds, [0.125, 1, 5]);
  assert.equal(interceptArtifact.data.intercept.detection_probability, null);
  console.log('Web HTTP intercept smoke passed: exact sources, timing-only bounds, lossless export');
  app.dom.threshold.value = '-90';
  await app.click('conclusion-run');
  assert.equal(calls.length, 6); assert.match(calls[5].url, /observation-conclusion$/);
  assert.match(app.dom.conclusion.textContent, /Заключение по окну наблюдения/);
  assert.match(app.dom.conclusion.textContent, /Вероятность обнаружения: unknown/);
  app.click('conclusion-export');
  const conclusionArtifact = JSON.parse(await app.blobs[2].text());
  assert.equal(conclusionArtifact.format, 'openradioinspector-observation-conclusion');
  assert.equal(conclusionArtifact.data.threshold_dbm, -90);
  assert.equal(conclusionArtifact.data.conclusion.method, 'window_observation_conclusion');
  assert.equal(conclusionArtifact.data.conclusion.detection_probability, null);
  console.log('Web HTTP conclusion smoke passed: window conclusion, disclaimers, lossless export');
  app.dom['journal-gap'].value = '15';
  await app.click('journal-run');
  assert.equal(calls.length, 7); assert.match(calls[6].url, /session-journal$/);
  assert.match(app.dom.journal.textContent, /Журнал сеанса по архиву/);
  assert.match(app.dom.journal.textContent, /SHA-256 записи:/);
  app.click('journal-export');
  const journalArtifact = JSON.parse(await app.blobs[3].text());
  assert.equal(journalArtifact.format, 'openradioinspector-session-journal');
  assert.equal(journalArtifact.data.max_gap_seconds, 15);
  assert.equal(journalArtifact.data.journal.method, 'archive_session_journal');
  console.log('Web HTTP session journal smoke passed: archive journal, SHA-256 digests, lossless export');
  app.dom.threshold.value = '-90'; app.dom.durations.value = '0.5, 2';
  await app.click('period-run');
  assert.equal(calls.length, 8); assert.match(calls[7].url, /period-conclusion$/);
  assert.match(app.dom.period.textContent, /Заключение за период по архиву сеанса/);
  assert.match(app.dom.period.textContent, /Вероятность обнаружения: unknown/);
  app.click('period-export');
  const periodArtifact = JSON.parse(await app.blobs[4].text());
  assert.equal(periodArtifact.format, 'openradioinspector-period-conclusion');
  assert.equal(periodArtifact.data.threshold_dbm, -90);
  assert.equal(periodArtifact.data.conclusion.method, 'archive_period_observation_conclusion');
  assert.equal(periodArtifact.data.conclusion.detection_probability, null);
  console.log('Web HTTP period conclusion smoke passed: archive period runs, disclaimers, lossless export');
  app.dom['dossier-frequency'].value = '100000000'; app.dom.threshold.value = '-95';
  await app.click('dossier-run');
  assert.equal(calls.length, 9); assert.match(calls[8].url, /candidate-dossier$/);
  assert.match(app.dom.dossier.textContent, /Карточка кандидата по архиву сеанса/);
  assert.match(app.dom.dossier.textContent, /SHA-256 записи:/);
  app.click('dossier-export');
  const dossierArtifact = JSON.parse(await app.blobs[5].text());
  assert.equal(dossierArtifact.format, 'openradioinspector-candidate-dossier');
  assert.equal(dossierArtifact.data.frequency_hz, 100000000);
  assert.equal(dossierArtifact.data.threshold_dbm, -95);
  assert.equal(dossierArtifact.data.dossier.method, 'archive_candidate_dossier');
  console.log('Web HTTP candidate dossier smoke passed: archive episodes, SHA-256 digest, lossless export');
  app.dom['baseline-until'].value = '2026-11-08T12:00:45Z'; app.dom['baseline-increase'].value = '2';
  await app.click('baseline-run');
  assert.equal(calls.length, 10); assert.match(calls[9].url, /archive-baseline$/);
  assert.match(app.dom.baseline.textContent, /Отличия от эталона по архиву сеанса/);
  assert.match(app.dom.baseline.textContent, /SHA-256 эталона:/);
  app.click('baseline-export');
  const baselineArtifact = JSON.parse(await app.blobs[6].text());
  assert.equal(baselineArtifact.format, 'openradioinspector-baseline-difference');
  assert.equal(baselineArtifact.data.increase_db, 2);
  assert.equal(baselineArtifact.data.difference.method, 'archive_baseline_difference');
  console.log('Web HTTP archive baseline smoke passed: two-period median baseline, SHA-256 digests, lossless export');
  app.update([], 'context-two', 'spectrum-two'); assert.equal(app.dom.run.disabled, true); assert.equal(app.dom.summary.textContent, '');
  console.log('Web HTTP context smoke passed: 5 × 101 raw bins, offsets -2..2, anchor 4, incomplete side, repeated load, edit, scope reset');
}
async function occupancyAnalysis() {
  const app = setup(); app.update();
  const response = payload();
  response.occupancy = { method: 'sample_fraction', comparison: 'strictly_greater', threshold_dbm: -60,
    sample_count: response.items.length, exceedance_counts: Array(response.points).fill(1),
    sample_fractions: Array(response.points).fill(1 / response.items.length),
    acquisition_span_seconds: 6, acquisition_covered_seconds: 4, acquisition_gap_seconds: 2,
    acquisition_gap_count: 1, rf_time_occupancy: null };
  const first = app.click('occupancy-run');
  assert.match(app.requests[0].url, /sweep-occupancy$/);
  assert.equal(JSON.parse(app.requests[0].options.body).threshold_dbm, -60);
  app.respond(0, response); await first;
  assert.match(app.dom.occupancy.textContent, /Порог: > -60 dBm/);
  assert.match(app.dom.occupancy.textContent, /Разрывы: 1, всего 2 с/);
  const frozen = app.dom.occupancy.textContent;
  app.update([sweep(99)]); assert.equal(app.dom.occupancy.textContent, frozen);
  app.dom.threshold.value = '-70'; app.dom.threshold.listeners.input();
  assert.equal(app.dom.occupancy.textContent, '');
  const bad = app.click('occupancy-run'); app.respond(1, response); await bad;
  assert.equal(app.dom.occupancy.textContent, ''); assert.equal(app.dom.canvas.hidden, true);
  app.dom.threshold.value = '-60';
  const late = app.click('occupancy-run'); app.update([], 'new-session', 'new-stream');
  app.respond(2, response); await late; assert.equal(app.dom.occupancy.textContent, '');
  assert.equal(app.dom['occupancy-run'].disabled, true);
  const invalid = setup(); invalid.update(); invalid.dom.threshold.value = '';
  await invalid.click('occupancy-run'); assert.equal(invalid.requests.length, 0);
  for (const change of [ {sample_count: 99}, {rf_time_occupancy: 0.5}, {acquisition_gap_seconds: -1},
      {sample_fractions: Array(response.points).fill(2)}, {exceedance_counts: []} ]) {
    const broken = setup(); broken.update(); const work = broken.click('occupancy-run');
    broken.respond(0, {...response, occupancy: {...response.occupancy, ...change}}); await work;
    assert.equal(broken.dom.occupancy.textContent, ''); assert.equal(broken.dom.canvas.hidden, true);
  }
}
async function occupancyExport() {
  const app = setup(); app.update();
  const data = payload();
  data.occupancy = {method:'sample_fraction', comparison:'strictly_greater', threshold_dbm:-60,
    sample_count:5, exceedance_counts:Array(data.points).fill(1), sample_fractions:Array(data.points).fill(.2),
    acquisition_span_seconds:6, acquisition_covered_seconds:4, acquisition_gap_seconds:2,
    acquisition_gap_count:1, rf_time_occupancy:null};
  // Exact numeric tokens and nested keys survive despite JavaScript's parsed precision.
  data.items.forEach(item => { item.settings.large_counter = 9007199254740992; });
  const all = sources(); all.forEach(item => { item.settings.large_counter = 9007199254740992; });
  app.update(all);
  const rawData = JSON.stringify(data).replaceAll('9007199254740992', '9007199254740993');
  const raw = '{"contract":"openradioinspector-platform","contract_version":1,"data":' + rawData + '}';
  const work = app.click('occupancy-run');
  app.requests[0].resolve(streamResponse([Buffer.from(raw)])); await work;
  assert.equal(app.dom.export.disabled, false, app.dom.status.textContent);
  app.click('export'); assert.deepEqual(app.downloads, ['sweep-occupancy.json']);
  const artifact = await app.blobs[0].text();
  assert.ok(artifact.includes(rawData)); assert.ok(artifact.includes('9007199254740993'));
  assert.equal(JSON.parse(artifact).format, 'openradioinspector-sweep-occupancy');
  assert.equal(app.requests.length, 1);
  app.dom.threshold.listeners.input(); assert.equal(app.dom.export.disabled, true);
  app.click('export'); assert.equal(app.blobs.length, 1);
  for (const timer of app.timers.values()) if (timer.ms === 0) timer.fn();
  assert.deepEqual(app.revoked, ['blob:occupancy']);
}
async function sharedOccupancyFixture() {
  const raw = fs.readFileSync(require('node:path').join(__dirname, 'fixtures/sweep-occupancy-v1.json'));
  const data = JSON.parse(raw).data, app = setup();
  const all = data.items.map(item => ({...item, stream_id:data.stream_id, frequencies_hz:data.frequencies_hz}));
  app.update(all, data.session_id, data.stream_id); app.choose(data.anchor_id); app.dom.threshold.value = '-97';
  const work = app.click('occupancy-run'); app.requests[0].resolve(streamResponse([raw])); await work;
  assert.match(app.dom.occupancy.textContent, /Порог: > -97 dBm · 5 свипов/);
  assert.match(app.dom.occupancy.textContent, /Разрывы: 4,/);
  assert.equal((app.dom.occupancy.textContent.match(/2\/5 · 40.0%/g) || []).length, 3);
  app.click('export'); const artifact = await app.blobs[0].text();
  assert.ok(artifact.includes('9007199254740993'));
  assert.deepEqual(JSON.parse(artifact).data, data);
}
async function interceptAnalysisAndExport() {
  const app = setup(); app.update();
  app.dom.durations.value = '2, 0.5';
  const response = payload();
  response.durations_seconds = [0.5, 2];
  response.intercept = {
    method: 'periodic_scan_bounds', durations_seconds: [0.5, 2], cycle_count: 4,
    cycle_time_seconds: 4, covered_time_seconds: 2, covered_fraction: 0.5,
    revisit_seconds: { min: 1, median: 1, max: 1 },
    covered_cycle_seconds: { min: 0.5, median: 0.5, max: 0.5 },
    blind_seconds: { min: 0.5, median: 0.5, max: 0.5 },
    guaranteed_seconds: { lower: 0.5, sequential: 0.5, upper: 0.5 },
    intercept: [
      { seconds: 0.5, lower: 1, sequential: 1, upper: 1 },
      { seconds: 2, lower: 1, sequential: 1, upper: 1 },
    ],
    detection_probability: null,
  };
  response.items.forEach(item => { item.settings.large_counter = 9007199254740992; });
  const all = sources(); all.forEach(item => { item.settings.large_counter = 9007199254740992; });
  app.update(all);
  const rawData = JSON.stringify(response).replaceAll('9007199254740992', '9007199254740993');
  const raw = '{"contract":"openradioinspector-platform","contract_version":1,"data":' + rawData + '}';
  const first = app.click('intercept-run');
  assert.match(app.requests[0].url, /sweep-intercept$/);
  assert.deepEqual(JSON.parse(app.requests[0].options.body).durations_seconds, [0.5, 2]);
  app.requests[0].resolve(streamResponse([Buffer.from(raw)])); await first;
  assert.match(app.dom.intercept.textContent, /циклов: 4/);
  assert.equal(app.dom['intercept-export'].disabled, false);
  app.click('intercept-export');
  assert.deepEqual(app.downloads, ['sweep-intercept.json']);
  const artifact = await app.blobs[0].text();
  assert.ok(artifact.includes('9007199254740993'));
  assert.equal(JSON.parse(artifact).format, 'openradioinspector-sweep-intercept');
  app.dom.durations.listeners.input();
  assert.equal(app.dom['intercept-export'].disabled, true);
  assert.equal(app.dom.intercept.textContent, '');

  for (const badInput of ['', '0', '-1', '86401', '1, 1', 'nan']) {
    const invalid = setup(); invalid.update(); invalid.dom.durations.value = badInput;
    await invalid.click('intercept-run'); assert.equal(invalid.requests.length, 0);
  }
  for (const change of [
    { detection_probability: 0.5 },
    { cycle_count: 3 },
    { intercept: [{ seconds: 0.5, lower: 0.9, sequential: 0.5, upper: 1 }, { seconds: 2, lower: 1, sequential: 1, upper: 1 }] },
  ]) {
    const broken = setup(); broken.update(); broken.dom.durations.value = '0.5, 2';
    const work = broken.click('intercept-run');
    broken.respond(0, { ...response, intercept: { ...response.intercept, ...change } }); await work;
    assert.equal(broken.dom.intercept.textContent, ''); assert.equal(broken.dom.canvas.hidden, true);
  }
}
async function conclusionAnalysisAndExport() {
  const makeEnvelope = (threshold = -60) => {
    const win = payload();
    win.durations_seconds = [0.5, 2];
    win.intercept = {
      method: 'periodic_scan_bounds', durations_seconds: [0.5, 2], cycle_count: 4,
      cycle_time_seconds: 4, covered_time_seconds: 2, covered_fraction: 0.5,
      revisit_seconds: { min: 1, median: 1, max: 1 },
      covered_cycle_seconds: { min: 0.5, median: 0.5, max: 0.5 },
      blind_seconds: { min: 0.5, median: 0.5, max: 0.5 },
      guaranteed_seconds: { lower: 0.5, sequential: 0.5, upper: 0.5 },
      intercept: [
        { seconds: 0.5, lower: 1, sequential: 1, upper: 1 },
        { seconds: 2, lower: 1, sequential: 1, upper: 1 },
      ],
      detection_probability: null,
    };
    win.items.forEach(item => { item.settings.large_counter = 9007199254740992; });
    const conclusion = {
      method: 'window_observation_conclusion',
      conditions: {
        started_at: win.items[0].interval.started_at,
        ended_at: win.items.at(-1).interval.ended_at,
        duration_seconds: 64.000001,
        min_hz: win.frequencies_hz[0],
        max_hz: win.frequencies_hz.at(-1),
        points: win.points,
        level_unit: win.level_unit,
        sweeps: win.items.length,
        anchor_id: win.anchor_id,
        stream_id: win.stream_id,
        session_id: win.session_id,
        requested: win.requested,
        missing: win.missing,
        complete: win.complete,
        settings: win.items[2].settings,
      },
      peak: { level: -84, frequency_hz: win.frequencies_hz[0], offset: 0, sweep_id: win.items.at(-1).id },
      registered: threshold === null ? null : {
        threshold_dbm: threshold, comparison: 'strictly_greater', exceeding_samples: 0,
        sample_count: win.items.length, bins_with_exceedance: 0, bins: win.points,
        exceedance_counts: Array(win.points).fill(0), top_bins: [],
      },
      timing: {
        cycle_count: 4,
        bounds: [
          { seconds: 0.5, at_least: 1, sequential: 1, at_most: 1 },
          { seconds: 2, at_least: 1, sequential: 1, at_most: 1 },
        ],
        shortest_covering_seconds: 0.5,
        blind_median_seconds: 0.5,
        blind_max_seconds: 0.5,
      },
      detection_probability: null,
      not_established: [
        { code: 'absence', text: '«Не обнаружено» не означает «отсутствует».' },
        { code: 'probability', text: 'Вероятность обнаружения не оценивалась.' },
        { code: 'missed_transmitter', text: 'Активный передатчик мог остаться незамеченным.' },
        { code: 'one_frequency', text: 'Оценки даны для одной частоты сетки.' },
      ],
    };
    return { window: win, threshold_dbm: threshold, conclusion };
  };

  const app = setup();
  const all = sources(); all.forEach(item => { item.settings.large_counter = 9007199254740992; });
  app.update(all);
  app.dom.durations.value = '2, 0.5';
  app.dom.threshold.value = '-60';
  const env = makeEnvelope(-60);
  const rawData = JSON.stringify(env).replaceAll('9007199254740992', '9007199254740993');
  const raw = '{"contract":"openradioinspector-platform","contract_version":1,"data":' + rawData + '}';
  const first = app.click('conclusion-run');
  assert.match(app.requests[0].url, /observation-conclusion$/);
  assert.deepEqual(JSON.parse(app.requests[0].options.body), {
    sweep_id: 'source-4', before: 2, after: 2, durations_seconds: [0.5, 2], threshold_dbm: -60,
  });
  app.requests[0].resolve(streamResponse([Buffer.from(raw)])); await first;
  assert.match(app.dom.conclusion.textContent, /Заключение по окну наблюдения/);
  assert.match(app.dom.conclusion.textContent, /По порогу > -60 dBm/);
  assert.equal(app.dom['conclusion-export'].disabled, false);
  app.click('conclusion-export');
  assert.deepEqual(app.downloads, ['observation-conclusion.json']);
  const artifact = await app.blobs[0].text();
  assert.ok(artifact.includes('9007199254740993'));
  assert.equal(JSON.parse(artifact).format, 'openradioinspector-observation-conclusion');

  // Empty threshold is allowed for conclusion and sends threshold_dbm: null
  app.dom.threshold.value = '  '; app.dom.threshold.listeners.input();
  assert.equal(app.dom['conclusion-export'].disabled, true);
  const second = app.click('conclusion-run');
  assert.equal(JSON.parse(app.requests[1].options.body).threshold_dbm, null);
  app.respond(1, makeEnvelope(null)); await second;
  assert.match(app.dom.conclusion.textContent, /Порог не задан/);

  // Fail-closed: missing 'absence' disclaimer or non-null detection_probability is rejected
  for (const brokenConclusion of [
    { detection_probability: 0.5 },
    { not_established: env.conclusion.not_established.filter(e => e.code !== 'absence') },
  ]) {
    const broken = setup(); broken.update(all); broken.dom.durations.value = '0.5, 2'; broken.dom.threshold.value = '-60';
    const work = broken.click('conclusion-run');
    broken.respond(0, { ...env, conclusion: { ...env.conclusion, ...brokenConclusion } }); await work;
    assert.equal(broken.dom.conclusion.textContent, ''); assert.equal(broken.dom.canvas.hidden, true);
  }
}
async function journalAnalysisAndExport() {
  const makeJournalEnvelope = (maxGap = 2.5, from = null, until = null) => {
    const source = {
      session_id: 'session/1', stream_id: 'tiny/1', from, until,
      boundary: 4, sweeps_boundary: 3, sweeps: 3, events: 4,
      record_sha256: 'a'.repeat(64), journal_sha256: 'b'.repeat(64),
    };
    const threshold = maxGap ?? 3;
    const journal = {
      method: 'archive_session_journal',
      source,
      conditions: {
        session_id: 'session/1', stream_id: 'tiny/1', session_name: 'Смена 1',
        from, until,
        started_at: '2026-11-08T12:30:01.000001Z', ended_at: '2026-11-08T12:31:07.000002Z',
        duration_seconds: 66.000001, before_seconds: null, after_seconds: null,
        sweeps: 3, boundary: 4, sweeps_boundary: 3,
        median_cycle_seconds: 1, break_threshold_seconds: threshold,
        threshold_from: maxGap === null ? 'median_cycle' : 'option',
        events: 4, listed_events: 1,
      },
      events: [
        { sequence: 1, event_type: 'session.started', occurred_at: '2026-11-08T12:30:00Z', large_seq_note: 9007199254740992 },
      ],
      counts: { 'session.started': 1, 'sweep.received': 3 },
      breaks: {
        count: 1, total_seconds: 10, share: 10 / 66.000001,
        largest: [{
          from: '2026-11-08T12:30:02Z', until: '2026-11-08T12:30:12Z', seconds: 10,
          after_sweep_id: 'source-1', before_sweep_id: 'source-2', events: [],
        }],
      },
      not_established: [
        { code: 'selection', text: 'Журнал относится к событиям и свипам, записанным в архив к моменту чтения.' },
        { code: 'ether', text: 'Журнал описывает запись, а не эфир.' },
      ],
    };
    return { source, max_gap_seconds: maxGap, journal };
  };

  const app = setup(); app.update();
  app.dom['journal-gap'].value = '2.5';
  const env = makeJournalEnvelope(2.5);
  const rawData = JSON.stringify(env).replaceAll('9007199254740992', '9007199254740993');
  const raw = '{"contract":"openradioinspector-platform","contract_version":1,"data":' + rawData + '}';
  const first = app.click('journal-run');
  assert.match(app.requests[0].url, /\/api\/v1\/sessions\/session%2F1\/session-journal$/);
  assert.deepEqual(JSON.parse(app.requests[0].options.body), {
    stream_id: 'tiny/1', from: null, until: null, max_gap_seconds: 2.5,
  });
  app.requests[0].resolve(streamResponse([Buffer.from(raw)])); await first;
  assert.match(app.dom.journal.textContent, /Журнал сеанса по архиву/);
  assert.match(app.dom.journal.textContent, /Порог разрыва: > 2\.5 с \(задан явно\)/);
  assert.match(app.dom.journal.textContent, new RegExp('a'.repeat(64)));
  assert.equal(app.dom['journal-export'].disabled, false);
  app.click('journal-export');
  assert.deepEqual(app.downloads, ['session-journal.json']);
  const artifact = await app.blobs[0].text();
  assert.ok(artifact.includes('9007199254740993'));
  assert.equal(JSON.parse(artifact).format, 'openradioinspector-session-journal');

  // Empty gap sends max_gap_seconds: null
  app.dom['journal-gap'].value = '  '; app.dom['journal-gap'].listeners.input();
  assert.equal(app.dom['journal-export'].disabled, true);
  assert.equal(app.dom.journal.textContent, '');
  const second = app.click('journal-run');
  assert.equal(JSON.parse(app.requests[1].options.body).max_gap_seconds, null);
  app.respond(1, makeJournalEnvelope(null)); await second;
  assert.match(app.dom.journal.textContent, /3 мед\. цикла/);

  for (const badGap of ['0', '-1', '0.0000001', 'nan', '1,2']) {
    const invalid = setup(); invalid.update(); invalid.dom['journal-gap'].value = badGap;
    await invalid.click('journal-run'); assert.equal(invalid.requests.length, 0);
  }
  for (const mutate of [
    d => d.max_gap_seconds = 5,
    d => d.source.record_sha256 = 'z'.repeat(64),
    d => d.journal.method = 'wrong',
    d => d.journal.not_established = d.journal.not_established.filter(e => e.code !== 'ether'),
  ]) {
    const broken = setup(); broken.update(); broken.dom['journal-gap'].value = '2.5';
    const work = broken.click('journal-run');
    const tampered = makeJournalEnvelope(2.5); mutate(tampered);
    broken.respond(0, tampered); await work;
    assert.equal(broken.dom.journal.textContent, '');
  }
}
async function periodAnalysisAndExport() {
  const makePeriodEnvelope = (threshold = -60, durations = [0.5, 2]) => {
    const source = {
      session_id: 'session/1', stream_id: 'tiny/1', from: null, until: null,
      boundary: 3, sweeps: 3, record_sha256: 'c'.repeat(64),
    };
    const run = {
      started_at: '2026-11-08T12:30:01.000001Z', ended_at: '2026-11-08T12:31:07.000002Z',
      duration_seconds: 66.000001, first_sweep_id: 'source-1', last_sweep_id: 'source-3',
      min_hz: 100, max_hz: 700, points: 7, sweeps: 3, settings_variants: 1,
      registered: {
        threshold_dbm: threshold, comparison: 'strictly_greater', exceeding_samples: 0,
        sample_count: 3, bins_with_exceedance: 0, bins: 7,
        exceedance_counts: Array(7).fill(0), top_bins: [],
      },
      peak: { level: -87, frequency_hz: 100, offset: 0, sweep_id: 'source-3' },
      timing: {
        cycle_count: 2,
        bounds: durations.map(d => ({ seconds: d, at_least: 0.5, sequential: 1, at_most: 1 })),
        shortest_covering_seconds: 1, blind_median_seconds: 0.5, blind_max_seconds: 0.5,
      },
      period_share: 1,
      large_run_note: 9007199254740992,
    };
    const conclusion = {
      method: 'archive_period_observation_conclusion',
      source,
      conditions: {
        session_id: 'session/1', stream_id: 'tiny/1', from: null, until: null,
        started_at: run.started_at, ended_at: run.ended_at, duration_seconds: run.duration_seconds,
        before_seconds: null, after_seconds: null, sweeps: 3, runs: 1, boundary: 3,
      },
      runs: [run],
      registered: {
        threshold_dbm: threshold, comparison: 'strictly_greater', exceeding_samples: 0,
        samples: 21, runs_with_exceedance: 0,
      },
      peak: { level: -87, frequency_hz: 100, offset: 0, sweep_id: 'source-3', run: 1 },
      between_sweeps: { count: 2, total_seconds: 1, largest: [] },
      durations_seconds: durations,
      detection_probability: null,
      not_established: [
        { code: 'selection', text: 'Заключение относится к свипам, записанным в архив к моменту чтения.' },
        { code: 'absence', text: '«Не обнаружено» не означает «отсутствует».' },
        { code: 'probability', text: 'Вероятность обнаружения не оценивалась.' },
        { code: 'missed_transmitter', text: 'Активный передатчик мог остаться незамеченным.' },
        { code: 'one_frequency', text: 'Оценки даны для одной частоты сетки.' },
      ],
    };
    return { source, threshold_dbm: threshold, durations_seconds: durations, conclusion };
  };

  const app = setup(); app.update();
  app.dom.threshold.value = '-60'; app.dom.durations.value = '2, 0.5';
  const env = makePeriodEnvelope(-60, [0.5, 2]);
  const rawData = JSON.stringify(env).replaceAll('9007199254740992', '9007199254740993');
  const raw = '{"contract":"openradioinspector-platform","contract_version":1,"data":' + rawData + '}';
  const first = app.click('period-run');
  assert.match(app.requests[0].url, /\/api\/v1\/sessions\/session%2F1\/period-conclusion$/);
  assert.deepEqual(JSON.parse(app.requests[0].options.body), {
    stream_id: 'tiny/1', from: null, until: null, threshold_dbm: -60, durations_seconds: [0.5, 2],
  });
  app.requests[0].resolve(streamResponse([Buffer.from(raw)])); await first;
  assert.match(app.dom.period.textContent, /Заключение за период по архиву сеанса/);
  assert.match(app.dom.period.textContent, new RegExp('c'.repeat(64)));
  assert.equal(app.dom['period-export'].disabled, false);
  app.click('period-export');
  assert.deepEqual(app.downloads, ['period-conclusion.json']);
  const artifact = await app.blobs[0].text();
  assert.ok(artifact.includes('9007199254740993'));
  assert.equal(JSON.parse(artifact).format, 'openradioinspector-period-conclusion');

  // Empty threshold is rejected before sending for period-conclusion
  const invalid = setup(); invalid.update(); invalid.dom.threshold.value = '  ';
  await invalid.click('period-run'); assert.equal(invalid.requests.length, 0);

  for (const mutate of [
    d => d.conclusion.detection_probability = 0.5,
    d => d.source.record_sha256 = 'z'.repeat(64),
    d => d.conclusion.not_established = d.conclusion.not_established.filter(e => e.code !== 'absence'),
  ]) {
    const broken = setup(); broken.update(); broken.dom.threshold.value = '-60'; broken.dom.durations.value = '0.5, 2';
    const work = broken.click('period-run');
    const tampered = makePeriodEnvelope(-60, [0.5, 2]); mutate(tampered);
    broken.respond(0, tampered); await work;
    assert.equal(broken.dom.period.textContent, '');
  }
}
async function dossierAnalysisAndExport() {
  const makeDossierEnvelope = (frequency = 100000000, threshold = -60, maxGap = null) => {
    const source = {
      session_id: 'session/1', stream_id: 'tiny/1', from: null, until: null,
      boundary: 3, sweeps: 3, frequency_hz: frequency, record_sha256: 'd'.repeat(64),
    };
    const dossier = {
      method: 'archive_candidate_dossier',
      source,
      conditions: {
        session_id: 'session/1', stream_id: 'tiny/1', from: null, until: null,
        started_at: '2026-11-08T12:30:01.000001Z', ended_at: '2026-11-08T12:31:07.000002Z',
        duration_seconds: 66.000001, before_seconds: null, after_seconds: null,
        sweeps: 3, boundary: 3, frequency_hz: frequency, threshold_dbm: threshold,
        comparison: 'strictly_greater', median_cycle_seconds: 1,
        break_threshold_seconds: maxGap ?? 3,
        threshold_from: maxGap === null ? 'median_cycle' : 'option',
        covering_sweeps: 3, settings_variants: 1, breaks: 0,
        large_dossier_note: 9007199254740992,
      },
      levels: {
        exceeding_sweeps: 2, min: -55, median: -50, max: -45, max_sweep_id: 'source-2',
      },
      episodes: {
        count: 1, total_seconds: 2.5, single_sweep: 0, kept: 1, share: 2.5 / 66.000001,
        list: [{
          from: '2026-11-08T12:30:01.000001Z', until: '2026-11-08T12:30:03.500001Z',
          seconds: 2.5, sweeps: 2, first_sweep_id: 'source-1', last_sweep_id: 'source-2',
          min_level: -55, max_level: -45, peak_sweep_id: 'source-2',
          width: { bins: 2, min_hz: frequency, max_hz: frequency + 100, sweep_id: 'source-2', reaches_edge: false },
        }],
      },
      schedule: null,
      not_established: [
        { code: 'selection', text: 'Карточка относится к свипам, записанным в архив к моменту чтения.' },
        { code: 'identification', text: 'Превышение порога на частоте не опознаёт источник.' },
        { code: 'absence', text: 'Отсутствие превышений не означает отсутствия передатчика.' },
        { code: 'probability', text: 'Короткие передачи между свипами могли остаться незамеченными.' },
        { code: 'width', text: 'Ширина посчитана по отсчётам сетки строго выше того же порога.' },
      ],
    };
    return { source, frequency_hz: frequency, threshold_dbm: threshold, max_gap_seconds: maxGap, dossier };
  };

  const app = setup(); app.update();
  app.dom['dossier-frequency'].value = '100000000'; app.dom.threshold.value = '-60';
  const env = makeDossierEnvelope(100000000, -60, null);
  const rawData = JSON.stringify(env).replaceAll('9007199254740992', '9007199254740993');
  const raw = '{"contract":"openradioinspector-platform","contract_version":1,"data":' + rawData + '}';
  const first = app.click('dossier-run');
  assert.match(app.requests[0].url, /\/api\/v1\/sessions\/session%2F1\/candidate-dossier$/);
  assert.deepEqual(JSON.parse(app.requests[0].options.body), {
    stream_id: 'tiny/1', from: null, until: null, frequency_hz: 100000000, threshold_dbm: -60, max_gap_seconds: null,
  });
  app.requests[0].resolve(streamResponse([Buffer.from(raw)])); await first;
  assert.match(app.dom.dossier.textContent, /Карточка кандидата по архиву сеанса/);
  assert.match(app.dom.dossier.textContent, new RegExp('d'.repeat(64)));
  assert.equal(app.dom['dossier-export'].disabled, false);
  app.click('dossier-export');
  assert.deepEqual(app.downloads, ['candidate-dossier.json']);
  const artifact = await app.blobs[0].text();
  assert.ok(artifact.includes('9007199254740993'));
  assert.equal(JSON.parse(artifact).format, 'openradioinspector-candidate-dossier');

  app.dom['dossier-frequency'].value = '100100000'; app.dom['dossier-frequency'].listeners.input();
  assert.equal(app.dom['dossier-export'].disabled, true);
  assert.equal(app.dom.dossier.textContent, '');

  for (const badFreq of ['', '  ', '100.5', '-1', '1e8', '9007199254740992']) {
    const invalid = setup(); invalid.update(); invalid.dom['dossier-frequency'].value = badFreq;
    await invalid.click('dossier-run'); assert.equal(invalid.requests.length, 0);
  }
  for (const mutate of [
    d => d.frequency_hz = 200000000,
    d => d.source.record_sha256 = 'z'.repeat(64),
    d => d.dossier.method = 'wrong',
    d => d.dossier.not_established = d.dossier.not_established.filter(e => e.code !== 'absence'),
  ]) {
    const broken = setup(); broken.update();
    broken.dom['dossier-frequency'].value = '100000000'; broken.dom.threshold.value = '-60';
    const work = broken.click('dossier-run');
    const tampered = makeDossierEnvelope(100000000, -60, null); mutate(tampered);
    broken.respond(0, tampered); await work;
    assert.equal(broken.dom.dossier.textContent, '');
  }
}
async function baselineAnalysisAndExport() {
  const makeBaselineEnvelope = (increase = 6) => {
    const source = {
      session_id: 'session/1', stream_id: 'tiny/1',
      from: '2026-11-08T12:30:30Z', until: null,
      baseline_from: null, baseline_until: '2026-11-08T12:30:30Z',
      boundary: 6, sweeps: 3, baseline_sweeps: 3,
      record_sha256: 'e'.repeat(64), baseline_sha256: 'f'.repeat(64),
    };
    const bin = {
      offset: 0, frequency_hz: 100000000, baseline_dbm: -90,
      exceeding: 2, samples: 3, increase_db: 35, level_dbm: -55,
      sweep_id: 'source-5', first_at: '2026-11-08T12:30:31Z', last_at: '2026-11-08T12:30:32Z',
    };
    const difference = {
      method: 'archive_baseline_difference',
      source,
      conditions: {
        session_id: 'session/1', stream_id: 'tiny/1',
        from: '2026-11-08T12:30:30Z', until: null,
        started_at: '2026-11-08T12:30:31Z', ended_at: '2026-11-08T12:30:35Z',
        duration_seconds: 4, before_seconds: 1, after_seconds: null,
        sweeps: 3, boundary: 6, increase_db: increase, comparison: 'at_least',
        baseline: {
          from: null, until: '2026-11-08T12:30:30Z',
          started_at: '2026-11-08T12:30:00Z', ended_at: '2026-11-08T12:30:05Z',
          duration_seconds: 5, before_seconds: null, after_seconds: 25, sweeps: 3,
        },
        between_seconds: 26,
        large_baseline_note: 9007199254740992,
      },
      runs: [{
        started_at: '2026-11-08T12:30:31Z', ended_at: '2026-11-08T12:30:35Z',
        duration_seconds: 4, first_sweep_id: 'source-4', last_sweep_id: 'source-6',
        min_hz: 100000000, max_hz: 100200000, points: 3, sweeps: 3,
        compared: true, baseline_sweeps: 3, settings_variants: 1,
        registered: {
          increase_db: increase, comparison: 'at_least',
          exceeding_samples: 2, samples: 9, bins_with_exceedance: 1,
        },
        baseline_levels: [-90, -91, -92],
        bins: [bin],
      }],
      registered: {
        increase_db: increase, comparison: 'at_least',
        exceeding_samples: 2, samples: 9, runs_compared: 1, runs_without_baseline: 0,
      },
      peak: { ...bin, run: 1 },
      not_established: [
        { code: 'selection', text: 'Заключение относится к свипам, записанным в архив к моменту чтения.' },
        { code: 'absence', text: '«Не обнаружено» не означает «отсутствует».' },
        { code: 'probability', text: 'Вероятность обнаружения не оценивалась.' },
        { code: 'missed_transmitter', text: 'Активный передатчик мог остаться незамеченным.' },
        { code: 'polluted', text: 'Эталон — медиана по свипам эталонного периода.' },
        { code: 'stale', text: 'Эталон мог устареть.' },
      ],
    };
    return { source, increase_db: increase, difference };
  };

  const app = setup(); app.update();
  app.dom['baseline-until'].value = '2026-11-08T12:30:30Z'; app.dom['baseline-increase'].value = '6';
  const env = makeBaselineEnvelope(6);
  const rawData = JSON.stringify(env).replaceAll('9007199254740992', '9007199254740993');
  const raw = '{"contract":"openradioinspector-platform","contract_version":1,"data":' + rawData + '}';
  const first = app.click('baseline-run');
  assert.match(app.requests[0].url, /\/api\/v1\/sessions\/session%2F1\/archive-baseline$/);
  assert.deepEqual(JSON.parse(app.requests[0].options.body), {
    stream_id: 'tiny/1', baseline_from: null, baseline_until: '2026-11-08T12:30:30Z',
    from: null, until: null, increase_db: 6,
  });
  app.requests[0].resolve(streamResponse([Buffer.from(raw)])); await first;
  assert.match(app.dom.baseline.textContent, /Отличия от эталона по архиву сеанса/);
  assert.match(app.dom.baseline.textContent, new RegExp('f'.repeat(64)));
  assert.equal(app.dom['baseline-export'].disabled, false);
  app.click('baseline-export');
  assert.deepEqual(app.downloads, ['archive-baseline.json']);
  const artifact = await app.blobs[0].text();
  assert.ok(artifact.includes('9007199254740993'));
  assert.equal(JSON.parse(artifact).format, 'openradioinspector-baseline-difference');

  // Neither baseline-until nor journal-from is rejected before fetch
  const missingPeriods = setup(); missingPeriods.update();
  await missingPeriods.click('baseline-run'); assert.equal(missingPeriods.requests.length, 0);

  for (const badInc of ['', '  ', '-1', '120.5', 'nan']) {
    const invalid = setup(); invalid.update();
    invalid.dom['baseline-until'].value = '2026-11-08T12:30:30Z';
    invalid.dom['baseline-increase'].value = badInc;
    await invalid.click('baseline-run'); assert.equal(invalid.requests.length, 0);
  }
  for (const mutate of [
    d => d.increase_db = 12,
    d => d.source.baseline_sha256 = 'z'.repeat(64),
    d => d.difference.method = 'wrong',
    d => d.difference.not_established = d.difference.not_established.filter(e => e.code !== 'polluted'),
  ]) {
    const broken = setup(); broken.update();
    broken.dom['baseline-until'].value = '2026-11-08T12:30:30Z'; broken.dom['baseline-increase'].value = '6';
    const work = broken.click('baseline-run');
    const tampered = makeBaselineEnvelope(6); mutate(tampered);
    broken.respond(0, tampered); await work;
    assert.equal(broken.dom.baseline.textContent, '');
  }
}
(async () => {
  await baselineAnalysisAndExport(); await dossierAnalysisAndExport(); await periodAnalysisAndExport(); await journalAnalysisAndExport(); await conclusionAnalysisAndExport(); await interceptAnalysisAndExport(); await sharedOccupancyFixture(); await occupancyExport(); await occupancyAnalysis(); await happyAndFrozen(); await inputBoundaries(); await corruptResponses(); await exactOrder(); await staleAndLifecycle(); await retainedAnchorReload();
  await bodiesAndStatuses(); await fullDrawing(); await platformIntegration(); if (process.argv[4]) await httpSmoke(process.argv[4]);
  console.log('sweep-context behavior checks completed');
})().catch(error => { console.error(error); process.exitCode = 1; });
