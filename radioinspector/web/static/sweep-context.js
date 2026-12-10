(() => {
  "use strict";

  // Read-only archive presentation. Window selection and compatibility belong to the core.
  const dom = Object.fromEntries(["anchor", "before", "after", "run", "clear", "source", "pinned", "status", "summary", "items", "selected", "canvas", "threshold", "occupancy-run", "occupancy", "export", "durations", "intercept-run", "intercept-export", "intercept", "conclusion-run", "conclusion-export", "conclusion", "journal-from", "journal-until", "journal-gap", "journal-run", "journal-export", "journal", "period-run", "period-export", "period", "dossier-frequency", "dossier-run", "dossier-export", "dossier", "baseline-from", "baseline-until", "baseline-increase", "baseline-run", "baseline-export", "baseline"]
    .map(name => [name, document.getElementById(`context-${name}`)]));
  if (!dom.status) return;
  const MAX_RESPONSE_BYTES = 2000000;
  let scope = "", snapshot = {}, sweeps = [], pending = null, generation = 0, pinned = null, result = null, chosen = null;
  let connected = true, suspended = false, resultJSON = null, interceptJSON = null, conclusionJSON = null, journalJSON = null, periodJSON = null, dossierJSON = null, baselineJSON = null;
  const object = value => value !== null && typeof value === "object" && !Array.isArray(value);
  const finite = value => typeof value === "number" && Number.isFinite(value);
  const scopeIdentity = value => typeof value === "string" && value.trim().length > 0 &&
    !Array.from(value).some(character => character.length === 1 && /[\uD800-\uDFFF]/.test(character));
  const identity = value => scopeIdentity(value) && Array.from(value).length <= 128;
  const clone = value => JSON.parse(JSON.stringify(value));
  function equal(a, b) {
    if (a === b) return true;
    if (Array.isArray(a) && Array.isArray(b)) return a.length === b.length && a.every((v, i) => equal(v, b[i]));
    return object(a) && object(b) && Object.keys(a).length === Object.keys(b).length &&
      Object.keys(a).every(key => Object.hasOwn(b, key) && equal(a[key], b[key]));
  }

  // Do not use Date for ordering sub-millisecond timestamps or localeCompare for exact IDs.
  function utc(value) {
    const match = typeof value === "string" && /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(?:Z|\+00:00)$/.exec(value);
    const date = match && new Date(`${match[1]}Z`);
    if (!match || match[0] !== value || match[1].startsWith("0000-") || !Number.isFinite(date.getTime()) || date.toISOString().slice(0, 19) !== match[1]) {
      throw new Error("Некорректное время UTC");
    }
    return `${match[1]}.${(match[2] || "").padEnd(6, "0")}`;
  }
  function interval(value) {
    if (!object(value) || utc(value.started_at) > utc(value.ended_at)) throw new Error("Некорректный интервал UTC");
    return `${value.started_at} … ${value.ended_at}`;
  }
  function sameInterval(a, b) {
    interval(a); interval(b);
    return utc(a.started_at) === utc(b.started_at) && utc(a.ended_at) === utc(b.ended_at);
  }
  function idCompare(a, b) {
    const left = Array.from(a, c => c.codePointAt(0)), right = Array.from(b, c => c.codePointAt(0));
    for (let i = 0; i < Math.min(left.length, right.length); i++) if (left[i] !== right[i]) return left[i] - right[i];
    return left.length - right.length; // Unicode scalar order equals UTF-8 byte order for valid IDs.
  }
  function ordered(a, b) {
    const left = utc(a.interval.started_at), right = utc(b.interval.started_at);
    return left === right ? idCompare(a.id, b.id) : left < right ? -1 : 1;
  }
  function sourceValid(source, frequencies, points) {
    if (!object(source) || !identity(source.id) || source.level_unit !== "dBm" ||
        !Number.isSafeInteger(points) || points < 1 || points > 16384 ||
        !Array.isArray(frequencies) || frequencies.length !== points ||
        !frequencies.every((v, i) => Number.isSafeInteger(v) && v >= 0 && (!i || v >= frequencies[i - 1])) ||
        !Array.isArray(source.levels) || source.levels.length !== points || !source.levels.every(finite) ||
        !window.oriSweepSettings.valid(source.settings)) throw new Error("Некорректный dBm свип, сетка или записанные настройки");
    interval(source.interval);
  }
  function count(name) {
    const raw = dom[name].value.trim(), value = Number(raw);
    if (!/^\d+$/.test(raw) || !Number.isSafeInteger(value) || value < 0 || value > 16) throw new Error("N1 и N2: целые числа от 0 до 16");
    return value;
  }
  function validate(data, request) {
    if (!object(data) || data.session_id !== request.sessionId || data.stream_id !== request.streamId ||
        data.anchor_id !== request.source.id || data.order !== "started_at_then_id" || data.level_unit !== "dBm" ||
        !object(data.requested) || data.requested.before !== request.before || data.requested.after !== request.after ||
        !object(data.available) || !object(data.missing) || !Array.isArray(data.items)) {
      throw new Error("Ответ не соответствует зафиксированному якорю, области или запросу N1/N2");
    }
    for (const side of ["before", "after"]) {
      if (!Number.isSafeInteger(data.available[side]) || data.available[side] < 0 || data.available[side] > request[side] ||
          !Number.isSafeInteger(data.missing[side]) || data.missing[side] !== request[side] - data.available[side]) {
        throw new Error("Некорректное число доступных или недостающих свипов");
      }
    }
    if (data.complete !== (data.missing.before === 0 && data.missing.after === 0) ||
        data.items.length !== data.available.before + 1 + data.available.after || data.items.length > 33 ||
        !Number.isSafeInteger(data.points) || data.points * data.items.length > 131072) throw new Error("Некорректный размер или полнота окна");
    const ids = new Set();
    const settings = window.oriSweepSettings.acquisition(request.source.settings);
    data.items.forEach((item, index) => {
      sourceValid(item, data.frequencies_hz, data.points);
      if (!Number.isSafeInteger(item.offset) || item.offset !== index - data.available.before || ids.has(item.id) ||
          !equal(window.oriSweepSettings.acquisition(item.settings), settings) ||
          (index && ordered(data.items[index - 1], item) >= 0)) {
        throw new Error("Некорректные смещения, порядок, ID или несовместимые настройки окна");
      }
      ids.add(item.id);
    });
    const anchor = data.items[data.available.before];
    if (anchor.id !== request.source.id || !equal(data.frequencies_hz, request.source.frequencies_hz) ||
        !equal(anchor.levels, request.source.levels) || !equal(anchor.settings, request.source.settings) ||
        !sameInterval(anchor.interval, request.source.interval)) throw new Error("Исходные данные якоря не совпадают с зафиксированным архивным свипом");
    return data;
  }
  function cancelReader(reader) {
    try { Promise.resolve(reader.cancel()).catch(() => {}); } catch (_) { /* Already closed. */ }
  }
  function cancel() {
    generation++;
    if (pending) {
      window.clearTimeout(pending.timer); pending.controller.abort();
      if (pending.reader) cancelReader(pending.reader);
      pending = null;
    }
  }
  function strictJSON(text) {
    // JSON.parse alone silently overwrites duplicate keys and accepts 1e999 as Infinity.
    // Scan structure first, comparing decoded keys exactly, including escaped spellings.
    let position = 0, dataJSON = null;
    const space = () => { while (/[\t\n\r ]/.test(text[position] || "!") && position < text.length) position++; };
    function string() {
      if (text[position] !== '"') throw new Error("Некорректный JSON");
      const start = position++;
      while (position < text.length) {
        if (text[position] === "\\") { position += 2; continue; }
        if (text[position++] === '"') return JSON.parse(text.slice(start, position));
      }
      throw new Error("Незавершённая строка JSON");
    }
    function visit(depth = 0) {
      space();
      if (text[position] === '"') { string(); return; }
      const opening = text[position];
      if (opening === "{" || opening === "[") {
        const closing = opening === "{" ? "}" : "]", keys = new Set(); position++; space();
        if (text[position] === closing) { position++; return; }
        while (position < text.length) {
          space();
          let key;
          if (opening === "{") {
            key = string();
            if (keys.has(key)) throw new Error("Повторяющийся ключ JSON");
            keys.add(key); space();
            if (text[position++] !== ":") throw new Error("Некорректный JSON");
          }
          space(); const start = position;
          visit(depth + 1);
          if (depth === 0 && key === "data") dataJSON = text.slice(start, position);
          space();
          const separator = text[position++];
          if (separator === closing) return;
          if (separator !== ",") throw new Error("Некорректный JSON");
        }
        throw new Error("Незавершённый JSON");
      }
      const start = position;
      while (position < text.length && !/[\t\n\r ,\]}]/.test(text[position])) position++;
      const value = JSON.parse(text.slice(start, position));
      if (typeof value === "number" && !finite(value)) throw new Error("Неконечное число JSON");
    }
    visit(); space();
    if (position !== text.length) throw new Error("Некорректный JSON");
    return { payload: JSON.parse(text), dataJSON };
  }
  async function readPayload(response, controller, current) {
    if (!response.body?.getReader) throw new Error("Сервер не предоставил потоковый ответ");
    const reader = response.body.getReader();
    if (pending) pending.reader = reader;
    let complete = false;
    try {
      const length = response.headers?.get("Content-Length");
      if (length != null && Number(length) > MAX_RESPONSE_BYTES) throw new Error("Ответ превышает предел 2 000 000 байт; данные не усечены");
      const chunks = []; let bytes = 0;
      while (true) {
        const part = await reader.read();
        if (current !== generation) return null;
        if (part.done) { complete = true; break; }
        bytes += part.value.byteLength;
        if (bytes > MAX_RESPONSE_BYTES) throw new Error("Ответ превышает предел 2 000 000 байт; данные не усечены");
        chunks.push(part.value);
      }
      // Bound every HTTP status before decoding; only 200 is a complete result.
      if (response.status !== 200) {
        const detail = response.status === 404 ? "сервер не поддерживает контекст либо сеанс/свип не найден" :
          response.status === 409 ? "окно несовместимо: сетка, единицы, настройки или предел точек" :
          response.status === 400 ? "сервер отклонил параметры" : response.status === 413 ? "превышен размер запроса" : `HTTP ${response.status}`;
        throw new Error(detail);
      }
      const body = new Uint8Array(bytes); let offset = 0;
      for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.byteLength; }
      return strictJSON(new TextDecoder("utf-8", { fatal: true }).decode(body));
    } finally {
      if (!complete) { controller.abort(); cancelReader(reader); }
      reader.releaseLock();
      if (pending?.reader === reader) pending.reader = null;
    }
  }
  function discard() {
    dom.occupancy.textContent = "";
    if (dom.intercept) dom.intercept.textContent = "";
    if (dom.conclusion) dom.conclusion.textContent = "";
    if (dom.journal) dom.journal.textContent = "";
    if (dom.period) dom.period.textContent = "";
    if (dom.dossier) dom.dossier.textContent = "";
    if (dom.baseline) dom.baseline.textContent = "";
    result = null; resultJSON = null; interceptJSON = null; conclusionJSON = null; journalJSON = null; periodJSON = null; dossierJSON = null; baselineJSON = null; dom.summary.textContent = ""; dom.selected.textContent = ""; dom.items.replaceChildren();
    dom.canvas.hidden = true; dom.canvas.getContext("2d").clearRect(0, 0, dom.canvas.width, dom.canvas.height);
  }
  function candidate() { return chosen?.id === dom.anchor.value ? chosen : sweeps.find(item => item.id === dom.anchor.value); }
  function controls() {
    const source = candidate();
    dom.run.disabled = suspended || !connected || Boolean(pending) || !source || !snapshot.sessionId || !snapshot.streamId;
    dom["occupancy-run"].disabled = dom.run.disabled;
    if (dom["intercept-run"]) dom["intercept-run"].disabled = dom.run.disabled;
    if (dom["conclusion-run"]) dom["conclusion-run"].disabled = dom.run.disabled;
    const archiveReady = !suspended && connected && !pending && Boolean(snapshot.sessionId) && Boolean(snapshot.streamId);
    if (dom["journal-run"]) dom["journal-run"].disabled = !archiveReady;
    if (dom["period-run"]) dom["period-run"].disabled = !archiveReady;
    if (dom["dossier-run"]) dom["dossier-run"].disabled = !archiveReady;
    if (dom["baseline-run"]) dom["baseline-run"].disabled = !archiveReady;
    if (dom.export) dom.export.disabled = suspended || !connected || Boolean(pending) || !resultJSON;
    if (dom["intercept-export"]) dom["intercept-export"].disabled = suspended || !connected || Boolean(pending) || !interceptJSON;
    if (dom["conclusion-export"]) dom["conclusion-export"].disabled = suspended || !connected || Boolean(pending) || !conclusionJSON;
    if (dom["journal-export"]) dom["journal-export"].disabled = suspended || !connected || Boolean(pending) || !journalJSON;
    if (dom["period-export"]) dom["period-export"].disabled = suspended || !connected || Boolean(pending) || !periodJSON;
    if (dom["dossier-export"]) dom["dossier-export"].disabled = suspended || !connected || Boolean(pending) || !dossierJSON;
    if (dom["baseline-export"]) dom["baseline-export"].disabled = suspended || !connected || Boolean(pending) || !baselineJSON;
    dom.anchor.disabled = suspended || !connected || (!sweeps.length && !chosen);
    dom.source.textContent = source ? `Для следующей загрузки: ${source.id}. ${chosen ? "Выбор сохранён локально; повторная загрузка проверит текущее окно архива." : "Выберите любой полученный dBm свип этого потока."}` : "Нет полученного архивного dBm свипа выбранного потока.";
    dom.pinned.textContent = pinned ? `Зафиксированный якорь (offset 0): ${pinned.source.id}\nСеанс: ${pinned.sessionId} · поток: ${pinned.streamId}\nUTC: ${interval(pinned.source.interval)}\nЗаписанные настройки: ${JSON.stringify(pinned.source.settings)}` : "Якорь не закреплён.";
  }
  function clear() {
    cancel(); discard(); pinned = null;
    dom.status.textContent = "Контекст только по кнопке. Новые свипы не меняют зафиксированный якорь или окно.";
    controls();
  }
  function update(next) {
    const nextScope = JSON.stringify([window.location.origin, next.sessionId, next.streamId]), previous = dom.anchor.value;
    const previousSource = candidate();
    snapshot = { sessionId: next.sessionId, streamId: next.streamId };
    sweeps = (next.sweeps || []).filter(item => item.stream_id === next.streamId && item.level_unit === "dBm" &&
      (!Object.hasOwn(item, "session_id") || item.session_id === next.sessionId));
    if (scope !== nextScope) chosen = null;
    else if (!chosen && previousSource && !sweeps.some(item => item.id === previous)) {
      try { chosen = clone(previousSource); } catch (_) { chosen = null; }
    }
    // A selected full source survives rolling pages so the user can explicitly reload
    // its now-larger after-window. It is not a persistent reference or an automatic capture.
    const choices = sweeps.map(item => chosen?.id === item.id ? chosen : item);
    if (chosen && !choices.some(item => item.id === chosen.id)) choices.push(chosen);
    const options = choices.map(item => {
      const option = document.createElement("option"); option.value = item.id;
      option.textContent = `${item.id} · ${item.interval?.started_at || "UTC неизвестно"}${chosen === item ? " · сохранённый выбор" : ""}`; return option;
    });
    dom.anchor.replaceChildren(...options);
    dom.anchor.value = scope === nextScope && choices.some(item => item.id === previous) ? previous : (sweeps.at(-1)?.id || "");
    if (scope !== nextScope) { scope = nextScope; clear(); }
    controls();
  }
  function setConnected(value) {
    connected = Boolean(value);
    if (!connected) { chosen = null; clear(); dom.status.textContent = "Нет соединения с ядром. После подключения загрузите контекст по кнопке."; }
    controls();
  }
  function draw(data, item) {
    const canvas = dom.canvas, ctx = canvas.getContext("2d"), width = canvas.width, height = canvas.height;
    ctx.fillStyle = "#07131c"; ctx.fillRect(0, 0, width, height);
    const left = 82, right = width - 24, top = 40, bottom = height - 40;
    const low = Math.min(...item.levels), high = Math.max(...item.levels), scale = Math.max(1, Math.abs(low), Math.abs(high));
    const pad = Math.max(0.08, (high / scale - low / scale) * 0.08), minimum = low / scale - pad, maximum = high / scale + pad;
    const first = data.frequencies_hz[0], last = data.frequencies_hz.at(-1);
    const x = frequency => left + (last === first ? 0.5 : (frequency - first) / (last - first)) * (right - left);
    const y = level => bottom - (level / scale - minimum) / (maximum - minimum) * (bottom - top);
    ctx.font = "12px monospace"; ctx.fillStyle = "#a3bac8";
    ctx.fillText(`${high} dBm`, 4, top); ctx.fillText(`${low} dBm`, 4, bottom);
    ctx.fillText(`Исходный спектр · offset ${item.offset} · dBm`, left, 20);
    ctx.fillText(`${first} Гц`, left, height - 12); ctx.textAlign = "right"; ctx.fillText(`${last} Гц`, right, height - 12); ctx.textAlign = "left";
    ctx.strokeStyle = "#60e4ef"; ctx.fillStyle = "#60e4ef"; ctx.lineWidth = 2; ctx.setLineDash([]); ctx.beginPath();
    // Every raw bin, including repeated frequencies. A single bin remains visible.
    item.levels.forEach((level, index) => {
      if (index) ctx.lineTo(x(data.frequencies_hz[index]), y(level)); else ctx.moveTo(x(data.frequencies_hz[index]), y(level));
    });
    ctx.stroke(); ctx.fillRect(x(first) - 2, y(item.levels[0]) - 2, 4, 4); canvas.hidden = false;
    canvas.setAttribute("aria-label", `Исходный спектр ${item.id}, offset ${item.offset}, все ${data.points} точек dBm. Якорь: ${data.anchor_id}.`);
  }
  function select(index) {
    if (!result || !Number.isSafeInteger(index) || index < 0 || index >= result.items.length) return;
    const item = result.items[index];
    dom.selected.textContent = `Показан свип: ${item.id} · offset ${item.offset}${item.offset === 0 ? " · ЯКОРЬ" : " · контекст, не якорь"}\nUTC: ${interval(item.interval)}\nЗаписанные настройки: ${JSON.stringify(item.settings)}\nВсе ${result.points} исходных точек · dBm, частоты в Гц.`;
    Array.from(dom.items.children).forEach((row, i) => row.children[0].setAttribute("aria-pressed", String(i === index)));
    draw(result, item);
  }
  function render(data) {
    result = data;
    dom.summary.textContent = `Якорь: ${data.anchor_id} · offset 0\nЗапрошено N1=${data.requested.before}, N2=${data.requested.after}. Доступно до: ${data.available.before}, после: ${data.available.after}. Недостаёт до: ${data.missing.before}, после: ${data.missing.after}.\n${data.complete ? "Полное окно" : "Неполное окно архива"}: ${data.items.length} свипов × ${data.points} точек = ${data.items.length * data.points} исходных точек dBm.\nПорядок: начало UTC, затем точный ID (UTF-8). Общая сетка без интерполяции; совпадают записанные настройки приёма.`;
    dom.items.replaceChildren(...data.items.map((item, index) => {
      const row = document.createElement("li"), button = document.createElement("button"), text = document.createElement("p");
      button.type = "button"; button.className = "button";
      button.textContent = `Показать offset ${item.offset}: ${item.id}${item.offset === 0 ? " · ЯКОРЬ" : ""}`;
      button.addEventListener("click", () => { if (result === data) select(index); });
      text.textContent = `ID: ${item.id}\nUTC: ${interval(item.interval)}\nЗаписанные настройки: ${JSON.stringify(item.settings)} · dBm`;
      row.replaceChildren(button, text); return row;
    }));
    select(data.available.before);
  }
  function validateOccupancy(data, threshold) {
    const value = data.occupancy, samples = data.items.length;
    if (!object(value) || value.method !== "sample_fraction" || value.comparison !== "strictly_greater" ||
        value.threshold_dbm !== threshold || value.sample_count !== samples || value.rf_time_occupancy !== null ||
        !Array.isArray(value.exceedance_counts) || value.exceedance_counts.length !== data.points ||
        !Array.isArray(value.sample_fractions) || value.sample_fractions.length !== data.points ||
        !value.exceedance_counts.every((count, i) => Number.isSafeInteger(count) && count >= 0 && count <= samples &&
          finite(value.sample_fractions[i]) && Math.abs(value.sample_fractions[i] - count / samples) < 1e-12) ||
        !["acquisition_span_seconds", "acquisition_covered_seconds", "acquisition_gap_seconds"].every(key => finite(value[key]) && value[key] >= 0) ||
        value.acquisition_covered_seconds > value.acquisition_span_seconds ||
        Math.abs(value.acquisition_span_seconds - value.acquisition_covered_seconds - value.acquisition_gap_seconds) > 1e-6 ||
        !Number.isSafeInteger(value.acquisition_gap_count) || value.acquisition_gap_count < 0 || value.acquisition_gap_count >= samples) {
      throw new Error("Некорректный результат занятости или полноты наблюдения");
    }
    return value;
  }
  function renderOccupancy(data, value) {
    // Ranking is presentation only; measurements and fractions come from the core.
    const ranked = data.frequencies_hz.map((hz, index) => ({ hz, index, count: value.exceedance_counts[index] }))
      .sort((a, b) => b.count - a.count || a.index - b.index).slice(0, 20);
    dom.occupancy.textContent = `Порог: > ${value.threshold_dbm} dBm · ${value.sample_count} свипов\n` +
      `Интервал архива: ${value.acquisition_span_seconds} с; объединение интервалов сканирования: ${value.acquisition_covered_seconds} с\n` +
      `Разрывы: ${value.acquisition_gap_count}, всего ${value.acquisition_gap_seconds} с. Занятость по времени RF неизвестна.\n` +
      `Наиболее активные точки: ${ranked.length} из ${data.points} (одинаковые частоты сохраняются отдельно)\n` +
      ranked.map(row => `${row.hz} Гц [${row.index}] · ${row.count}/${value.sample_count} · ${(100 * value.sample_fractions[row.index]).toFixed(1)}%`).join("\n");
  }
  function parseDurations() {
    const raw = (dom.durations?.value || "").trim();
    if (!raw) throw new Error("Введите 1–16 длительностей передачи в секундах");
    const parts = raw.split(",").map(s => s.trim());
    if (parts.length < 1 || parts.length > 16) throw new Error("Допустимо от 1 до 16 длительностей передачи");
    const values = parts.map(part => {
      if (!/^[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$/.test(part)) throw new Error("Длительности задаются числами в секундах через запятую");
      const value = Number(part);
      if (!finite(value) || value <= 0 || value > 86400) throw new Error("Каждая длительность должна быть в пределах (0, 86400] с");
      return value;
    });
    if (new Set(values).size !== values.length) throw new Error("Длительности должны быть различными");
    return [...values].sort((a, b) => a - b);
  }
  function validSpread(spread, active) {
    if (!object(spread)) return false;
    const keys = ["min", "median", "max"];
    if (!active) return keys.every(k => spread[k] === null);
    return keys.every(k => finite(spread[k]) && spread[k] >= 0) && spread.min <= spread.median + 1e-12 && spread.median <= spread.max + 1e-12;
  }
  function validateIntercept(data, durations) {
    const value = data.intercept, cycles = data.items.length - 1;
    if (!Array.isArray(data.durations_seconds) || !equal(data.durations_seconds, durations) ||
        !object(value) || value.method !== "periodic_scan_bounds" || !equal(value.durations_seconds, durations) ||
        value.cycle_count !== cycles || value.detection_probability !== null ||
        !finite(value.cycle_time_seconds) || value.cycle_time_seconds < 0 ||
        !finite(value.covered_time_seconds) || value.covered_time_seconds < 0 || value.covered_time_seconds > value.cycle_time_seconds + 1e-12 ||
        !validSpread(value.revisit_seconds, cycles > 0) || !validSpread(value.covered_cycle_seconds, cycles > 0) ||
        !validSpread(value.blind_seconds, cycles > 0) || !object(value.guaranteed_seconds) ||
        !Array.isArray(value.intercept) || value.intercept.length !== durations.length) {
      throw new Error("Некорректный результат границ перехвата");
    }
    const resolved = value.cycle_time_seconds > 0;
    if (resolved ? (!finite(value.covered_fraction) || value.covered_fraction < 0 || value.covered_fraction > 1) : value.covered_fraction !== null) {
      throw new Error("Некорректная доля покрытия циклов");
    }
    for (const model of ["lower", "sequential", "upper"]) {
      const g = value.guaranteed_seconds[model];
      if (resolved ? (!finite(g) || g < 0) : g !== null) throw new Error("Некорректная гарантированная длительность");
    }
    if (resolved && (value.guaranteed_seconds.upper > value.guaranteed_seconds.sequential + 1e-12 ||
        value.guaranteed_seconds.sequential > value.guaranteed_seconds.lower + 1e-12)) {
      throw new Error("Несогласованный порядок гарантированных длительностей");
    }
    value.intercept.forEach((row, index) => {
      if (!object(row) || row.seconds !== durations[index]) throw new Error("Некорректная строка границ перехвата");
      if (!resolved) {
        if (row.lower !== null || row.sequential !== null || row.upper !== null) throw new Error("Оценки без циклов должны быть null");
      } else {
        if (![row.lower, row.sequential, row.upper].every(v => finite(v) && v >= 0 && v <= 1) ||
            row.lower > row.sequential + 1e-12 || row.sequential > row.upper + 1e-12) {
          throw new Error("Нарушен порядок оценок lower <= sequential <= upper");
        }
      }
    });
    return value;
  }
  function renderIntercept(_data, value) {
    if (!dom.intercept) return;
    const resolved = value.cycle_time_seconds > 0;
    const pct = v => v === null ? "unknown" : `${(100 * v).toFixed(2)}%`;
    const sec = v => v === null ? "unknown" : `${v} с`;
    const head = `Циклов: ${value.cycle_count} · время циклов: ${value.cycle_time_seconds} с · покрытие циклов: ${value.covered_time_seconds} с (${pct(value.covered_fraction)})\n` +
      `Слепое время цикла (медиана / макс): ${sec(value.blind_seconds.median)} / ${sec(value.blind_seconds.max)}\n` +
      `Наименьшая длительность совпадения с отсчётом (lower / sequential / upper): ${sec(value.guaranteed_seconds.lower)} / ${sec(value.guaranteed_seconds.sequential)} / ${sec(value.guaranteed_seconds.upper)}\n` +
      `Вероятность обнаружения: unknown (уровень сигнала, SNR и детектор здесь не моделируются)\n`;
    const rows = value.intercept.map(row =>
      `τ = ${row.seconds} с → lower: ${resolved ? pct(row.lower) : "unknown"} · sequential: ${resolved ? pct(row.sequential) : "unknown"} · upper: ${resolved ? pct(row.upper) : "unknown"}`
    ).join("\n");
    dom.intercept.textContent = head + rows;
  }
  function validateConclusion(envelope, request) {
    if (!object(envelope) || Object.keys(envelope).length !== 3 ||
        !Object.hasOwn(envelope, "window") || !Object.hasOwn(envelope, "threshold_dbm") || !Object.hasOwn(envelope, "conclusion")) {
      throw new Error("Некорректный конверт заключения по окну");
    }
    const windowData = validate(envelope.window, request);
    const intercept = validateIntercept(windowData, request.durations);
    if (envelope.threshold_dbm !== request.threshold) throw new Error("Сервер вернул другой порог заключения");
    const c = envelope.conclusion;
    if (!object(c) || c.method !== "window_observation_conclusion" || c.detection_probability !== null ||
        !object(c.conditions) || c.conditions.session_id !== windowData.session_id ||
        c.conditions.stream_id !== windowData.stream_id || c.conditions.anchor_id !== windowData.anchor_id ||
        c.conditions.sweeps !== windowData.items.length || c.conditions.points !== windowData.points ||
        c.conditions.complete !== windowData.complete || !finite(c.conditions.duration_seconds) || c.conditions.duration_seconds < 0 ||
        !object(c.peak) || !finite(c.peak.level) || !Number.isSafeInteger(c.peak.offset) ||
        c.peak.offset < 0 || c.peak.offset >= windowData.points || c.peak.frequency_hz !== windowData.frequencies_hz[c.peak.offset] ||
        !object(c.timing) || c.timing.cycle_count !== intercept.cycle_count ||
        !Array.isArray(c.timing.bounds) || c.timing.bounds.length !== request.durations.length ||
        !Array.isArray(c.not_established) || c.not_established.length < 4 ||
        !c.not_established.every(e => object(e) && typeof e.code === "string" && typeof e.text === "string" && e.text.length > 0) ||
        !c.not_established.some(e => e.code === "absence") || !c.not_established.some(e => e.code === "probability")) {
      throw new Error("Некорректный результат заключения по окну наблюдения");
    }
    if (request.threshold === null) {
      if (c.registered !== null) throw new Error("Заключение без порога не должно содержать превышений");
    } else {
      const r = c.registered;
      if (!object(r) || r.threshold_dbm !== request.threshold || r.comparison !== "strictly_greater" ||
          r.sample_count !== windowData.items.length || r.bins !== windowData.points ||
          !Array.isArray(r.exceedance_counts) || r.exceedance_counts.length !== windowData.points ||
          !Number.isSafeInteger(r.exceeding_samples) || r.exceeding_samples < 0 ||
          !Array.isArray(r.top_bins) || r.top_bins.length > 5) {
        throw new Error("Некорректная сводка превышений порога в заключении");
      }
    }
    return { windowData, conclusion: c };
  }
  function renderConclusion(c) {
    if (!dom.conclusion) return;
    const pct = v => v === null ? "unknown" : `${(100 * v).toFixed(2)}%`;
    const regLine = c.registered === null
      ? "Порог не задан: уровни с порогом не сравнивались."
      : `По порогу > ${c.registered.threshold_dbm} ${c.conditions.level_unit}: ${c.registered.exceeding_samples} из ${c.registered.sample_count * c.registered.bins} отсчётов (${c.registered.bins_with_exceedance} из ${c.registered.bins} частот). Это не означает отсутствия устройств.`;
    const bounds = c.timing.bounds.map(b =>
      `τ = ${b.seconds} с → от ${pct(b.at_least)} · sequential ${pct(b.sequential)} · до ${pct(b.at_most)}`
    ).join("\n");
    const limits = c.not_established.map(e => `- ${e.text}`).join("\n");
    dom.conclusion.textContent =
      `Заключение по окну наблюдения (не является заключением об отсутствии устройств)\n` +
      `Условия: ${c.conditions.started_at} … ${c.conditions.ended_at} (${c.conditions.duration_seconds} с) · ${c.conditions.sweeps} свипов × ${c.conditions.points} точек · ${c.conditions.complete ? "полное окно" : "неполное окно"}\n` +
      `${regLine}\n` +
      `Пик окна: ${c.peak.level} ${c.conditions.level_unit} на ${c.peak.frequency_hz} Гц (${c.peak.sweep_id})\n` +
      `Вероятность обнаружения: unknown\n${bounds}\nЧто этим не доказано:\n${limits}`;
  }
  function downloadArtifact(format, rawJSON, filename) {
    if (!rawJSON || suspended || !connected || pending || !snapshot.sessionId || !snapshot.streamId) return;
    let url, link;
    try {
      // Keep the validated wire JSON: arbitrary metadata integers and decimal
      // tokens must not be rounded by a JSON.parse / JSON.stringify round trip.
      const artifact = `{"format":"${format}","format_version":1,"data":${rawJSON}}\n`;
      url = URL.createObjectURL(new Blob([artifact], {
        type: "application/json;charset=utf-8",
      }));
      link = document.createElement("a");
      link.href = url; link.download = filename;
      document.body.appendChild(link); link.click();
      dom.status.textContent = "JSON-артефакт передан браузеру; сохранение файла подтверждается браузером.";
    } catch (error) {
      dom.status.textContent = `Не удалось экспортировать результат: ${error.message}`;
    } finally {
      link?.remove();
      if (url) window.setTimeout(() => URL.revokeObjectURL(url), 0);
    }
  }
  function exportResult() {
    downloadArtifact("openradioinspector-sweep-occupancy", resultJSON, "sweep-occupancy.json");
  }
  function exportInterceptResult() {
    downloadArtifact("openradioinspector-sweep-intercept", interceptJSON, "sweep-intercept.json");
  }
  function exportConclusionResult() {
    downloadArtifact("openradioinspector-observation-conclusion", conclusionJSON, "observation-conclusion.json");
  }
  function exportJournalResult() {
    downloadArtifact("openradioinspector-session-journal", journalJSON, "session-journal.json");
  }
  function exportPeriodResult() {
    downloadArtifact("openradioinspector-period-conclusion", periodJSON, "period-conclusion.json");
  }
  function exportDossierResult() {
    downloadArtifact("openradioinspector-candidate-dossier", dossierJSON, "candidate-dossier.json");
  }
  function exportBaselineResult() {
    downloadArtifact("openradioinspector-baseline-difference", baselineJSON, "archive-baseline.json");
  }
  function validateBaseline(envelope, request) {
    const hex64 = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
    if (!object(envelope) || Object.keys(envelope).length !== 3 ||
        !Object.hasOwn(envelope, "source") || !Object.hasOwn(envelope, "increase_db") ||
        !Object.hasOwn(envelope, "difference")) {
      throw new Error("Некорректный конверт отличий от эталона");
    }
    if (envelope.increase_db !== request.increaseDb) {
      throw new Error("Сервер вернул другой прирост отличий от эталона");
    }
    const src = envelope.source, diff = envelope.difference;
    if (!object(src) || src.session_id !== request.sessionId || src.stream_id !== request.streamId ||
        !Number.isSafeInteger(src.boundary) || src.boundary < 0 ||
        !Number.isSafeInteger(src.sweeps) || src.sweeps < 1 ||
        !Number.isSafeInteger(src.baseline_sweeps) || src.baseline_sweeps < 1 ||
        !hex64(src.record_sha256) || !hex64(src.baseline_sha256) ||
        typeof src.baseline_until !== "string" || !src.baseline_until ||
        typeof src.from !== "string" || !src.from ||
        (request.baselineFrom === null ? src.baseline_from !== null : typeof src.baseline_from !== "string" || !src.baseline_from) ||
        (request.until === null ? src.until !== null : typeof src.until !== "string" || !src.until)) {
      throw new Error("Некорректный источник отличий от эталона");
    }
    if (!object(diff) || diff.method !== "archive_baseline_difference" || !equal(diff.source, src) ||
        !object(diff.conditions) || diff.conditions.session_id !== src.session_id || diff.conditions.stream_id !== src.stream_id ||
        diff.conditions.increase_db !== request.increaseDb || diff.conditions.comparison !== "at_least" ||
        diff.conditions.sweeps !== src.sweeps || diff.conditions.boundary !== src.boundary ||
        !finite(diff.conditions.duration_seconds) || diff.conditions.duration_seconds < 0 ||
        !finite(diff.conditions.between_seconds) ||
        !object(diff.conditions.baseline) || diff.conditions.baseline.sweeps !== src.baseline_sweeps ||
        !Array.isArray(diff.runs) || diff.runs.length < 1 ||
        !diff.runs.every(r => object(r) && typeof r.compared === "boolean" && Number.isSafeInteger(r.sweeps) && r.sweeps >= 1 &&
          Number.isSafeInteger(r.points) && r.points >= 1 && finite(r.duration_seconds) && r.duration_seconds >= 0) ||
        diff.runs.reduce((a, r) => a + r.sweeps, 0) !== src.sweeps ||
        !object(diff.registered) || diff.registered.increase_db !== request.increaseDb || diff.registered.comparison !== "at_least" ||
        !Number.isSafeInteger(diff.registered.exceeding_samples) || diff.registered.exceeding_samples < 0 ||
        !Number.isSafeInteger(diff.registered.samples) || diff.registered.samples < 0 ||
        !Number.isSafeInteger(diff.registered.runs_compared) || !Number.isSafeInteger(diff.registered.runs_without_baseline) ||
        diff.registered.runs_compared + diff.registered.runs_without_baseline !== diff.runs.length ||
        (diff.registered.exceeding_samples === 0 ? diff.peak !== null : (!object(diff.peak) || !finite(diff.peak.increase_db))) ||
        !Array.isArray(diff.not_established) || diff.not_established.length < 6 ||
        !diff.not_established.every(e => object(e) && typeof e.code === "string" && typeof e.text === "string" && e.text.length > 0) ||
        !diff.not_established.some(e => e.code === "selection") ||
        !diff.not_established.some(e => e.code === "absence") ||
        !diff.not_established.some(e => e.code === "polluted") ||
        !diff.not_established.some(e => e.code === "stale")) {
      throw new Error("Некорректный результат отличий от эталона");
    }
    return envelope;
  }
  function renderBaseline(envelope) {
    if (!dom.baseline) return;
    const diff = envelope.difference, cond = diff.conditions, reg = diff.registered, src = envelope.source;
    const regLine = reg.runs_compared === 0
      ? "Ни один участок наблюдения не сравнивался с эталоном: их сетки в эталоне нет."
      : reg.exceeding_samples === 0
        ? `По приросту >= ${reg.increase_db} dB отличий не зарегистрировано (${reg.samples} отсчётов). Это не означает отсутствия устройств.`
        : `По приросту >= ${reg.increase_db} dB: отличий ${reg.exceeding_samples} из ${reg.samples} отсчётов (сравнено участков: ${reg.runs_compared}/${diff.runs.length}) · наибольший прирост ${diff.peak.increase_db} dB на ${diff.peak.frequency_hz} Гц (${diff.peak.level_dbm} dBm против эталона ${diff.peak.baseline_dbm} dBm, ${diff.peak.sweep_id}, уч. ${diff.peak.run})`;
    const runLines = diff.runs.slice(0, 10).map((r, i) =>
      r.compared
        ? `Участок ${i + 1}: ${r.started_at} … ${r.ended_at} (${r.duration_seconds} с) · ${r.min_hz}…${r.max_hz} Гц (${r.points} точек, ${r.sweeps} свипов, эталон ${r.baseline_sweeps} свипов) · отличий: ${r.registered.exceeding_samples}/${r.registered.samples}`
        : `Участок ${i + 1}: ${r.started_at} … ${r.ended_at} (${r.duration_seconds} с) · ${r.min_hz}…${r.max_hz} Гц (${r.points} точек, ${r.sweeps} свипов) · сетки в эталоне нет`
    ).join("\n");
    const limits = diff.not_established.map(e => `- ${e.text}`).join("\n");
    dom.baseline.textContent =
      `Отличия от эталона по архиву сеанса (не является заключением об отсутствии устройств)\n` +
      `Сеанс: ${cond.session_id} · поток: ${cond.stream_id} · эталон: ${cond.baseline.started_at} … ${cond.baseline.ended_at} (${cond.baseline.sweeps} свипов) · наблюдение: ${cond.started_at} … ${cond.ended_at} (${cond.sweeps} свипов)\n` +
      `${regLine}\n${runLines}\n` +
      `SHA-256 эталона: ${src.baseline_sha256}\nSHA-256 наблюдения: ${src.record_sha256}\nЧто этим не доказано:\n${limits}`;
  }
  async function loadBaseline() {
    if (suspended || !connected || pending || !snapshot.sessionId || !snapshot.streamId) return;
    cancel(); discard(); pinned = null;
    let request, body;
    try {
      if (!scopeIdentity(snapshot.sessionId) || !scopeIdentity(snapshot.streamId)) {
        throw new Error("Некорректная область сеанса или потока");
      }
      const rawInc = (dom["baseline-increase"]?.value || "").trim();
      if (!rawInc || !/^[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$/.test(rawInc)) {
        throw new Error("Введите прирост к эталону от 0 до 120 dB");
      }
      const parsedInc = Number(rawInc);
      if (!finite(parsedInc) || parsedInc < 0 || parsedInc > 120) {
        throw new Error("Прирост должен быть конечным числом от 0 до 120 dB");
      }
      const increaseDb = parsedInc === 0 ? 0 : parsedInc;
      const rawBaseFrom = (dom["baseline-from"]?.value || "").trim();
      const rawBaseUntil = (dom["baseline-until"]?.value || "").trim();
      const rawFrom = (dom["journal-from"]?.value || "").trim();
      const rawUntil = (dom["journal-until"]?.value || "").trim();
      if (rawBaseUntil === "" && rawFrom === "") {
        throw new Error("Задайте конец эталона (Эталон по UTC) или начало наблюдения (Журнал с UTC)");
      }
      request = {
        sessionId: snapshot.sessionId,
        streamId: snapshot.streamId,
        baselineFrom: rawBaseFrom === "" ? null : rawBaseFrom,
        baselineUntil: rawBaseUntil === "" ? null : rawBaseUntil,
        from: rawFrom === "" ? null : rawFrom,
        until: rawUntil === "" ? null : rawUntil,
        increaseDb,
      };
      body = JSON.stringify({
        stream_id: request.streamId,
        baseline_from: request.baselineFrom,
        baseline_until: request.baselineUntil,
        from: request.from,
        until: request.until,
        increase_db: request.increaseDb,
      });
      if (new TextEncoder().encode(body).length > 8192) throw new Error("Запрос превышает предел 8192 байт UTF-8");
    } catch (error) { dom.status.textContent = error.message; controls(); return; }
    const current = generation, controller = new AbortController();
    const timer = window.setTimeout(() => {
      if (current !== generation) return;
      clear(); dom.status.textContent = "Отличия от эталона недоступны: таймаут 8 секунд. Повторите по кнопке.";
    }, 8000);
    pending = { controller, timer }; controls(); dom.status.textContent = "Запрос отличий от эталона по архиву…";
    try {
      const response = await fetch(`/api/v1/sessions/${encodeURIComponent(request.sessionId)}/archive-baseline`, {
        method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" }, cache: "no-store", signal: controller.signal, body,
      });
      if (current !== generation) { if (response.body?.cancel) cancelReader(response.body); return; }
      const received = await readPayload(response, controller, current);
      const payload = received?.payload;
      if (current !== generation) return;
      if (payload?.contract !== "openradioinspector-platform" || payload.contract_version !== 1) throw new Error("Неподдерживаемый контракт API");
      const validated = validateBaseline(payload.data, request);
      renderBaseline(validated);
      baselineJSON = received.dataJSON;
      dom.status.textContent = "Отличия от эталона зафиксированы как read-only снимок архива. Не является опознанием источника.";
    } catch (error) {
      if (current === generation) { discard(); dom.status.textContent = `Отличия от эталона недоступны: ${error.message}. Остальные панели продолжают работать.`; }
    } finally {
      window.clearTimeout(timer); if (current === generation) { pending = null; controls(); }
    }
  }
  function validateDossier(envelope, request) {
    const hex64 = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
    if (!object(envelope) || Object.keys(envelope).length !== 5 ||
        !Object.hasOwn(envelope, "source") || !Object.hasOwn(envelope, "frequency_hz") ||
        !Object.hasOwn(envelope, "threshold_dbm") || !Object.hasOwn(envelope, "max_gap_seconds") ||
        !Object.hasOwn(envelope, "dossier")) {
      throw new Error("Некорректный конверт карточки кандидата");
    }
    if (envelope.frequency_hz !== request.frequencyHz || envelope.threshold_dbm !== request.threshold ||
        envelope.max_gap_seconds !== request.maxGap) {
      throw new Error("Сервер вернул другую частоту, порог или порог разрыва карточки кандидата");
    }
    const src = envelope.source, d = envelope.dossier;
    if (!object(src) || src.session_id !== request.sessionId || src.stream_id !== request.streamId ||
        src.frequency_hz !== request.frequencyHz ||
        !Number.isSafeInteger(src.boundary) || src.boundary < 0 ||
        !Number.isSafeInteger(src.sweeps) || src.sweeps < 1 || !hex64(src.record_sha256) ||
        (request.from === null ? src.from !== null : typeof src.from !== "string" || !src.from) ||
        (request.until === null ? src.until !== null : typeof src.until !== "string" || !src.until)) {
      throw new Error("Некорректный источник карточки кандидата");
    }
    if (!object(d) || d.method !== "archive_candidate_dossier" || !equal(d.source, src) ||
        !object(d.conditions) || d.conditions.session_id !== src.session_id || d.conditions.stream_id !== src.stream_id ||
        d.conditions.frequency_hz !== request.frequencyHz || d.conditions.threshold_dbm !== request.threshold ||
        d.conditions.comparison !== "strictly_greater" ||
        d.conditions.sweeps !== src.sweeps || d.conditions.boundary !== src.boundary ||
        !Number.isSafeInteger(d.conditions.covering_sweeps) || d.conditions.covering_sweeps < 1 || d.conditions.covering_sweeps > src.sweeps ||
        !Number.isSafeInteger(d.conditions.settings_variants) || d.conditions.settings_variants < 1 ||
        !Number.isSafeInteger(d.conditions.breaks) || d.conditions.breaks < 0 ||
        !["none", "option", "median_cycle"].includes(d.conditions.threshold_from) ||
        !finite(d.conditions.duration_seconds) || d.conditions.duration_seconds < 0 ||
        !object(d.episodes) || !Number.isSafeInteger(d.episodes.count) || d.episodes.count < 0 ||
        !Number.isSafeInteger(d.episodes.single_sweep) || d.episodes.single_sweep < 0 || d.episodes.single_sweep > d.episodes.count ||
        !Array.isArray(d.episodes.list) || d.episodes.kept !== d.episodes.list.length || d.episodes.list.length > 1000 ||
        !finite(d.episodes.total_seconds) || d.episodes.total_seconds < 0 ||
        !finite(d.episodes.share) || d.episodes.share < 0 ||
        (d.episodes.count === 0 ? d.levels !== null : (!object(d.levels) || !Number.isSafeInteger(d.levels.exceeding_sweeps) || d.levels.exceeding_sweeps < 1 || !finite(d.levels.min) || !finite(d.levels.median) || !finite(d.levels.max))) ||
        (d.episodes.count < 2 ? d.schedule !== null : (!object(d.schedule) || d.schedule.intervals !== d.episodes.count - 1)) ||
        !Array.isArray(d.not_established) || d.not_established.length < 5 ||
        !d.not_established.every(e => object(e) && typeof e.code === "string" && typeof e.text === "string" && e.text.length > 0) ||
        !d.not_established.some(e => e.code === "selection") ||
        !d.not_established.some(e => e.code === "absence") ||
        !d.not_established.some(e => e.code === "probability")) {
      throw new Error("Некорректный результат карточки кандидата");
    }
    return envelope;
  }
  function renderDossier(envelope) {
    if (!dom.dossier) return;
    const d = envelope.dossier, c = d.conditions, ep = d.episodes, src = envelope.source;
    const lvLine = d.levels === null
      ? `По порогу > ${c.threshold_dbm} dBm: превышений не зарегистрировано (${c.covering_sweeps} отсчётов). Это не означает отсутствия устройств.`
      : `По порогу > ${c.threshold_dbm} dBm: превышений ${d.levels.exceeding_sweeps} из ${c.covering_sweeps} свипов · эпизодов: ${ep.count} (${ep.total_seconds} с, ${(100 * ep.share).toFixed(2)}%) · уровни ${d.levels.min} / ${d.levels.median} / ${d.levels.max} dBm (${d.levels.max_sweep_id})`;
    const epLines = ep.list.slice(0, 20).map(e =>
      `- ${e.from} … ${e.until} (${e.seconds} с, ${e.sweeps} свипов: ${e.first_sweep_id}…${e.last_sweep_id}) · пик ${e.max_level} dBm · ширина ${e.width.bins} точек (${e.width.min_hz}…${e.width.max_hz} Гц)`
    ).join("\n");
    const schedLine = d.schedule === null
      ? "Повторение: интервалов между началами эпизодов нет."
      : `Повторение (${d.schedule.intervals} интервалов): ${d.schedule.min_seconds} / ${d.schedule.median_seconds} / ${d.schedule.max_seconds} с · вне ±${d.schedule.tolerance_percent}% медианы: ${d.schedule.irregular}/${d.schedule.intervals}`;
    const limits = d.not_established.map(e => `- ${e.text}`).join("\n");
    dom.dossier.textContent =
      `Карточка кандидата по архиву сеанса (не является опознанием источника)\n` +
      `Сеанс: ${c.session_id} · поток: ${c.stream_id} · частота: ${c.frequency_hz} Гц · покрытие: ${c.covering_sweeps}/${c.sweeps} свипов (${c.started_at} … ${c.ended_at}, ${c.duration_seconds} с)\n` +
      `${lvLine}\n` +
      (epLines ? `${epLines}\n` : "") +
      `${schedLine}\nSHA-256 записи: ${src.record_sha256}\nЧто этим не доказано:\n${limits}`;
  }
  async function loadDossier() {
    if (suspended || !connected || pending || !snapshot.sessionId || !snapshot.streamId) return;
    cancel(); discard(); pinned = null;
    let request, body;
    try {
      if (!scopeIdentity(snapshot.sessionId) || !scopeIdentity(snapshot.streamId)) {
        throw new Error("Некорректная область сеанса или потока");
      }
      const rawFreq = (dom["dossier-frequency"]?.value || "").trim();
      if (!/^\d+$/.test(rawFreq)) throw new Error("Введите целую частоту кандидата в Гц");
      const frequencyHz = Number(rawFreq);
      if (!Number.isSafeInteger(frequencyHz) || frequencyHz < 0) {
        throw new Error("Частота кандидата должна быть целым числом герц от 0 до 9 007 199 254 740 991");
      }
      const rawThr = (dom.threshold?.value || "").trim();
      if (!rawThr || !finite(Number(rawThr))) throw new Error("Для карточки кандидата введите конечный порог dBm");
      const threshold = Number(rawThr);
      const rawFrom = (dom["journal-from"]?.value || "").trim();
      const rawUntil = (dom["journal-until"]?.value || "").trim();
      const rawGap = (dom["journal-gap"]?.value || "").trim();
      let maxGap = null;
      if (rawGap !== "") {
        if (!/^[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$/.test(rawGap)) {
          throw new Error("Порог разрыва задаётся положительным числом в секундах");
        }
        const parsed = Number(rawGap);
        if (!finite(parsed) || parsed <= 0 || parsed < 1e-6) {
          throw new Error("Порог разрыва должен быть не меньше 0.000001 с");
        }
        maxGap = parsed;
      }
      request = {
        sessionId: snapshot.sessionId,
        streamId: snapshot.streamId,
        from: rawFrom === "" ? null : rawFrom,
        until: rawUntil === "" ? null : rawUntil,
        frequencyHz,
        threshold,
        maxGap,
      };
      body = JSON.stringify({
        stream_id: request.streamId,
        from: request.from,
        until: request.until,
        frequency_hz: request.frequencyHz,
        threshold_dbm: request.threshold,
        max_gap_seconds: request.maxGap,
      });
      if (new TextEncoder().encode(body).length > 8192) throw new Error("Запрос превышает предел 8192 байт UTF-8");
    } catch (error) { dom.status.textContent = error.message; controls(); return; }
    const current = generation, controller = new AbortController();
    const timer = window.setTimeout(() => {
      if (current !== generation) return;
      clear(); dom.status.textContent = "Карточка кандидата недоступна: таймаут 8 секунд. Повторите по кнопке.";
    }, 8000);
    pending = { controller, timer }; controls(); dom.status.textContent = "Запрос карточки кандидата по архиву…";
    try {
      const response = await fetch(`/api/v1/sessions/${encodeURIComponent(request.sessionId)}/candidate-dossier`, {
        method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" }, cache: "no-store", signal: controller.signal, body,
      });
      if (current !== generation) { if (response.body?.cancel) cancelReader(response.body); return; }
      const received = await readPayload(response, controller, current);
      const payload = received?.payload;
      if (current !== generation) return;
      if (payload?.contract !== "openradioinspector-platform" || payload.contract_version !== 1) throw new Error("Неподдерживаемый контракт API");
      const validated = validateDossier(payload.data, request);
      renderDossier(validated);
      dossierJSON = received.dataJSON;
      dom.status.textContent = "Карточка кандидата зафиксирована как read-only снимок архива. Не является опознанием источника.";
    } catch (error) {
      if (current === generation) { discard(); dom.status.textContent = `Карточка кандидата недоступна: ${error.message}. Остальные панели продолжают работать.`; }
    } finally {
      window.clearTimeout(timer); if (current === generation) { pending = null; controls(); }
    }
  }
  function validatePeriod(envelope, request) {
    const hex64 = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
    if (!object(envelope) || Object.keys(envelope).length !== 4 ||
        !Object.hasOwn(envelope, "source") || !Object.hasOwn(envelope, "threshold_dbm") ||
        !Object.hasOwn(envelope, "durations_seconds") || !Object.hasOwn(envelope, "conclusion")) {
      throw new Error("Некорректный конверт заключения за период");
    }
    if (envelope.threshold_dbm !== request.threshold || !equal(envelope.durations_seconds, request.durations)) {
      throw new Error("Сервер вернул другой порог или длительности заключения за период");
    }
    const src = envelope.source, c = envelope.conclusion;
    if (!object(src) || src.session_id !== request.sessionId || src.stream_id !== request.streamId ||
        !Number.isSafeInteger(src.boundary) || src.boundary < 0 ||
        !Number.isSafeInteger(src.sweeps) || src.sweeps < 1 || !hex64(src.record_sha256) ||
        (request.from === null ? src.from !== null : typeof src.from !== "string" || !src.from) ||
        (request.until === null ? src.until !== null : typeof src.until !== "string" || !src.until)) {
      throw new Error("Некорректный источник заключения за период");
    }
    if (!object(c) || c.method !== "archive_period_observation_conclusion" || c.detection_probability !== null ||
        !equal(c.source, src) || !equal(c.durations_seconds, request.durations) ||
        !object(c.conditions) || c.conditions.session_id !== src.session_id || c.conditions.stream_id !== src.stream_id ||
        c.conditions.sweeps !== src.sweeps || c.conditions.boundary !== src.boundary ||
        !finite(c.conditions.duration_seconds) || c.conditions.duration_seconds < 0 ||
        !Array.isArray(c.runs) || c.runs.length < 1 || c.conditions.runs !== c.runs.length ||
        !c.runs.every(r => object(r) && Number.isSafeInteger(r.sweeps) && r.sweeps >= 1 &&
          Number.isSafeInteger(r.points) && r.points >= 1 && Number.isSafeInteger(r.settings_variants) && r.settings_variants >= 1 &&
          finite(r.duration_seconds) && r.duration_seconds >= 0 && finite(r.period_share) && r.period_share >= 0) ||
        c.runs.reduce((a, r) => a + r.sweeps, 0) !== src.sweeps ||
        !object(c.registered) || c.registered.threshold_dbm !== request.threshold || c.registered.comparison !== "strictly_greater" ||
        !Number.isSafeInteger(c.registered.exceeding_samples) || c.registered.exceeding_samples < 0 ||
        !Number.isSafeInteger(c.registered.samples) || c.registered.samples < src.sweeps ||
        !object(c.peak) || !finite(c.peak.level) || !Number.isSafeInteger(c.peak.run) || c.peak.run < 1 || c.peak.run > c.runs.length ||
        !object(c.between_sweeps) || c.between_sweeps.count !== src.sweeps - 1 ||
        !finite(c.between_sweeps.total_seconds) || c.between_sweeps.total_seconds < 0 ||
        !Array.isArray(c.between_sweeps.largest) || c.between_sweeps.largest.length > 5 ||
        !Array.isArray(c.not_established) || c.not_established.length < 5 ||
        !c.not_established.every(e => object(e) && typeof e.code === "string" && typeof e.text === "string" && e.text.length > 0) ||
        !c.not_established.some(e => e.code === "selection") ||
        !c.not_established.some(e => e.code === "absence") ||
        !c.not_established.some(e => e.code === "probability")) {
      throw new Error("Некорректный результат заключения за период");
    }
    return envelope;
  }
  function renderPeriod(envelope) {
    if (!dom.period) return;
    const c = envelope.conclusion, cond = c.conditions, reg = c.registered, bw = c.between_sweeps, src = envelope.source;
    const runsLines = c.runs.slice(0, 10).map((r, i) =>
      `Участок ${i + 1}: ${r.started_at} … ${r.ended_at} (${r.duration_seconds} с) · ${r.min_hz}…${r.max_hz} Гц (${r.points} точек, ${r.sweeps} свипов) · превышений: ${r.registered.exceeding_samples}/${r.sweeps * r.points} · пик ${r.peak.level} dBm на ${r.peak.frequency_hz} Гц (${r.peak.sweep_id})`
    ).join("\n");
    const limits = c.not_established.map(e => `- ${e.text}`).join("\n");
    dom.period.textContent =
      `Заключение за период по архиву сеанса (не является заключением об отсутствии устройств)\n` +
      `Сеанс: ${cond.session_id} · поток: ${cond.stream_id} · запись: ${cond.started_at} … ${cond.ended_at} (${cond.duration_seconds} с, ${cond.sweeps} свипов в ${cond.runs} уч.)\n` +
      `По порогу > ${reg.threshold_dbm} dBm: ${reg.exceeding_samples} из ${reg.samples} отсчётов (участков с превышением: ${reg.runs_with_exceedance}/${c.runs.length}). Пик периода: ${c.peak.level} dBm на ${c.peak.frequency_hz} Гц (${c.peak.sweep_id}, уч. ${c.peak.run})\n` +
      `Промежутки между свипами: переходов ${bw.count}, всего ${bw.total_seconds} с · Вероятность обнаружения: unknown\n` +
      `${runsLines}\nSHA-256 записи: ${src.record_sha256}\nЧто этим не доказано:\n${limits}`;
  }
  async function loadPeriod() {
    if (suspended || !connected || pending || !snapshot.sessionId || !snapshot.streamId) return;
    cancel(); discard(); pinned = null;
    let request, body;
    try {
      if (!scopeIdentity(snapshot.sessionId) || !scopeIdentity(snapshot.streamId)) {
        throw new Error("Некорректная область сеанса или потока");
      }
      const rawThr = (dom.threshold?.value || "").trim();
      if (!rawThr || !finite(Number(rawThr))) throw new Error("Для заключения за период введите конечный порог dBm");
      const threshold = Number(rawThr);
      const durations = parseDurations();
      const rawFrom = (dom["journal-from"]?.value || "").trim();
      const rawUntil = (dom["journal-until"]?.value || "").trim();
      request = {
        sessionId: snapshot.sessionId,
        streamId: snapshot.streamId,
        from: rawFrom === "" ? null : rawFrom,
        until: rawUntil === "" ? null : rawUntil,
        threshold,
        durations,
      };
      body = JSON.stringify({
        stream_id: request.streamId,
        from: request.from,
        until: request.until,
        threshold_dbm: request.threshold,
        durations_seconds: request.durations,
      });
      if (new TextEncoder().encode(body).length > 8192) throw new Error("Запрос превышает предел 8192 байт UTF-8");
    } catch (error) { dom.status.textContent = error.message; controls(); return; }
    const current = generation, controller = new AbortController();
    const timer = window.setTimeout(() => {
      if (current !== generation) return;
      clear(); dom.status.textContent = "Заключение за период недоступно: таймаут 8 секунд. Повторите по кнопке.";
    }, 8000);
    pending = { controller, timer }; controls(); dom.status.textContent = "Запрос заключения за период по архиву…";
    try {
      const response = await fetch(`/api/v1/sessions/${encodeURIComponent(request.sessionId)}/period-conclusion`, {
        method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" }, cache: "no-store", signal: controller.signal, body,
      });
      if (current !== generation) { if (response.body?.cancel) cancelReader(response.body); return; }
      const received = await readPayload(response, controller, current);
      const payload = received?.payload;
      if (current !== generation) return;
      if (payload?.contract !== "openradioinspector-platform" || payload.contract_version !== 1) throw new Error("Неподдерживаемый контракт API");
      const validated = validatePeriod(payload.data, request);
      renderPeriod(validated);
      periodJSON = received.dataJSON;
      dom.status.textContent = "Заключение за период зафиксировано как read-only снимок архива. Не является заключением об отсутствии устройств.";
    } catch (error) {
      if (current === generation) { discard(); dom.status.textContent = `Заключение за период недоступно: ${error.message}. Остальные панели продолжают работать.`; }
    } finally {
      window.clearTimeout(timer); if (current === generation) { pending = null; controls(); }
    }
  }
  function validateJournal(envelope, request) {
    const hex64 = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
    if (!object(envelope) || Object.keys(envelope).length !== 3 ||
        !Object.hasOwn(envelope, "source") || !Object.hasOwn(envelope, "max_gap_seconds") || !Object.hasOwn(envelope, "journal")) {
      throw new Error("Некорректный конверт журнала сеанса");
    }
    if (envelope.max_gap_seconds !== request.maxGap) throw new Error("Сервер вернул другой порог разрыва журнала");
    const src = envelope.source, j = envelope.journal;
    if (!object(src) || src.session_id !== request.sessionId || src.stream_id !== request.streamId ||
        !Number.isSafeInteger(src.boundary) || src.boundary < 0 ||
        !Number.isSafeInteger(src.sweeps_boundary) || src.sweeps_boundary < 0 ||
        !Number.isSafeInteger(src.sweeps) || src.sweeps < 1 ||
        !Number.isSafeInteger(src.events) || src.events < 0 ||
        !hex64(src.record_sha256) || !hex64(src.journal_sha256) ||
        (request.from === null ? src.from !== null : typeof src.from !== "string" || !src.from) ||
        (request.until === null ? src.until !== null : typeof src.until !== "string" || !src.until)) {
      throw new Error("Некорректный источник журнала сеанса");
    }
    if (!object(j) || j.method !== "archive_session_journal" || !equal(j.source, src) ||
        !object(j.conditions) || j.conditions.session_id !== src.session_id || j.conditions.stream_id !== src.stream_id ||
        j.conditions.sweeps !== src.sweeps || j.conditions.events !== src.events ||
        j.conditions.boundary !== src.boundary || j.conditions.sweeps_boundary !== src.sweeps_boundary ||
        !finite(j.conditions.duration_seconds) || j.conditions.duration_seconds < 0 ||
        !["none", "option", "median_cycle"].includes(j.conditions.threshold_from) ||
        !Array.isArray(j.events) || j.conditions.listed_events !== j.events.length ||
        !j.events.every(ev => object(ev) && Number.isSafeInteger(ev.sequence) && ev.sequence >= 1 &&
          typeof ev.event_type === "string" && ev.event_type.trim().length > 0 && typeof ev.occurred_at === "string" && ev.occurred_at.length > 0) ||
        !object(j.counts) ||
        !Object.values(j.counts).every(c => Number.isSafeInteger(c) && c >= 0) ||
        Object.values(j.counts).reduce((a, b) => a + b, 0) !== src.events ||
        !object(j.breaks) || !Number.isSafeInteger(j.breaks.count) || j.breaks.count < 0 ||
        !finite(j.breaks.total_seconds) || j.breaks.total_seconds < 0 ||
        !finite(j.breaks.share) || j.breaks.share < 0 ||
        !Array.isArray(j.breaks.largest) || j.breaks.largest.length > 5 ||
        !Array.isArray(j.not_established) || j.not_established.length < 2 ||
        !j.not_established.every(e => object(e) && typeof e.code === "string" && typeof e.text === "string" && e.text.length > 0) ||
        !j.not_established.some(e => e.code === "selection") || !j.not_established.some(e => e.code === "ether")) {
      throw new Error("Некорректный результат журнала сеанса");
    }
    return envelope;
  }
  function renderJournal(envelope) {
    if (!dom.journal) return;
    const j = envelope.journal, c = j.conditions, b = j.breaks, src = envelope.source;
    const rule = c.break_threshold_seconds === null
      ? "В периоде один свип: разрывы не оцениваются."
      : c.threshold_from === "option"
        ? `Порог разрыва: > ${c.break_threshold_seconds} с (задан явно)`
        : `Медианный цикл: ${c.median_cycle_seconds} с · порог разрыва: > ${c.break_threshold_seconds} с (3 мед. цикла)`;
    const continuity = c.break_threshold_seconds === null
      ? "Непрерывность: один свип в периоде."
      : b.count === 0
        ? `Непрерывность: разрывов длиннее ${c.break_threshold_seconds} с нет.`
        : `Непрерывность: разрывов ${b.count}, суммарно ${b.total_seconds} с из ${c.duration_seconds} с (${(100 * b.share).toFixed(2)}%).` +
          (b.largest.length ? "\n" + b.largest.map(e => `- ${e.from} … ${e.until} (${e.seconds} с) между ${e.after_sweep_id} и ${e.before_sweep_id} · событий внутри: ${e.events.length}`).join("\n") : "");
    const eventsLines = j.events.length
      ? `События сеанса (${j.events.length}, всего событий за период: ${src.events}):\n` +
        j.events.slice(0, 20).map(ev => `- ${ev.occurred_at} (№${ev.sequence}): ${ev.event_type}${ev.state ? ` (${ev.stream_id}: ${ev.state})` : ""}`).join("\n")
      : `Событий жизненного цикла за период нет (всего событий за период: ${src.events}).`;
    const limits = j.not_established.map(e => `- ${e.text}`).join("\n");
    dom.journal.textContent =
      `Журнал сеанса по архиву (описывает запись, а не эфир)\n` +
      `Сеанс: ${c.session_id} · поток: ${c.stream_id} · запись: ${c.started_at} … ${c.ended_at} (${c.duration_seconds} с, ${c.sweeps} свипов)\n` +
      `${rule}\n${continuity}\n${eventsLines}\n` +
      `SHA-256 записи: ${src.record_sha256}\nSHA-256 журнала: ${src.journal_sha256}\n` +
      `Что этим не доказано:\n${limits}`;
  }
  async function loadJournal() {
    if (suspended || !connected || pending || !snapshot.sessionId || !snapshot.streamId) return;
    cancel(); discard(); pinned = null;
    let request, body;
    try {
      if (!scopeIdentity(snapshot.sessionId) || !scopeIdentity(snapshot.streamId)) {
        throw new Error("Некорректная область сеанса или потока");
      }
      const rawFrom = (dom["journal-from"]?.value || "").trim();
      const rawUntil = (dom["journal-until"]?.value || "").trim();
      const rawGap = (dom["journal-gap"]?.value || "").trim();
      let maxGap = null;
      if (rawGap !== "") {
        if (!/^[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$/.test(rawGap)) {
          throw new Error("Порог разрыва задаётся положительным числом в секундах");
        }
        const parsed = Number(rawGap);
        if (!finite(parsed) || parsed <= 0 || parsed < 1e-6) {
          throw new Error("Порог разрыва должен быть не меньше 0.000001 с");
        }
        maxGap = parsed;
      }
      request = {
        sessionId: snapshot.sessionId,
        streamId: snapshot.streamId,
        from: rawFrom === "" ? null : rawFrom,
        until: rawUntil === "" ? null : rawUntil,
        maxGap,
      };
      body = JSON.stringify({
        stream_id: request.streamId,
        from: request.from,
        until: request.until,
        max_gap_seconds: request.maxGap,
      });
      if (new TextEncoder().encode(body).length > 8192) throw new Error("Запрос превышает предел 8192 байт UTF-8");
    } catch (error) { dom.status.textContent = error.message; controls(); return; }
    const current = generation, controller = new AbortController();
    const timer = window.setTimeout(() => {
      if (current !== generation) return;
      clear(); dom.status.textContent = "Журнал сеанса недоступен: таймаут 8 секунд. Повторите по кнопке.";
    }, 8000);
    pending = { controller, timer }; controls(); dom.status.textContent = "Запрос журнала сеанса по архиву…";
    try {
      const response = await fetch(`/api/v1/sessions/${encodeURIComponent(request.sessionId)}/session-journal`, {
        method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" }, cache: "no-store", signal: controller.signal, body,
      });
      if (current !== generation) { if (response.body?.cancel) cancelReader(response.body); return; }
      const received = await readPayload(response, controller, current);
      const payload = received?.payload;
      if (current !== generation) return;
      if (payload?.contract !== "openradioinspector-platform" || payload.contract_version !== 1) throw new Error("Неподдерживаемый контракт API");
      const validated = validateJournal(payload.data, request);
      renderJournal(validated);
      journalJSON = received.dataJSON;
      dom.status.textContent = "Журнал сеанса зафиксирован как read-only снимок архива. Описывает запись, а не эфир.";
    } catch (error) {
      if (current === generation) { discard(); dom.status.textContent = `Журнал сеанса недоступен: ${error.message}. Остальные панели продолжают работать.`; }
    } finally {
      window.clearTimeout(timer); if (current === generation) { pending = null; controls(); }
    }
  }
  async function load(mode = "context") {
    const withOccupancy = mode === true || mode === "occupancy";
    const withIntercept = mode === "intercept";
    const withConclusion = mode === "conclusion";
    if (suspended || !connected || pending || !candidate() || !snapshot.sessionId || !snapshot.streamId) return;
    cancel(); discard(); pinned = null;
    let request, body;
    try {
      const source = candidate();
      sourceValid(source, source.frequencies_hz, source.levels?.length);
      if (!scopeIdentity(snapshot.sessionId) || !scopeIdentity(snapshot.streamId) ||
          (Object.hasOwn(source, "session_id") && source.session_id !== snapshot.sessionId) ||
          sweeps.filter(item => item.id === source.id).length > 1) throw new Error("Некорректная или неоднозначная область/ID якоря");
      request = { ...snapshot, source: clone(source), before: count("before"), after: count("after") };
      const parameters = { sweep_id: request.source.id, before: request.before, after: request.after };
      if (withOccupancy) {
        const raw = dom.threshold.value.trim();
        if (!raw || !finite(Number(raw))) throw new Error("Введите конечный порог dBm");
        request.threshold = Number(raw); parameters.threshold_dbm = request.threshold;
      } else if (withIntercept) {
        request.durations = parseDurations(); parameters.durations_seconds = request.durations;
      } else if (withConclusion) {
        request.durations = parseDurations(); parameters.durations_seconds = request.durations;
        const raw = (dom.threshold?.value || "").trim();
        if (raw === "") {
          request.threshold = null; parameters.threshold_dbm = null;
        } else {
          if (!finite(Number(raw))) throw new Error("Введите конечный порог dBm или оставьте поле пустым");
          request.threshold = Number(raw); parameters.threshold_dbm = request.threshold;
        }
      }
      body = JSON.stringify(parameters);
      if (new TextEncoder().encode(body).length > 8192) throw new Error("Запрос превышает предел 8192 байт UTF-8");
    } catch (error) { dom.status.textContent = error.message; controls(); return; }
    pinned = request; chosen = clone(request.source);
    const current = generation, controller = new AbortController();
    const timer = window.setTimeout(() => {
      if (current !== generation) return;
      clear(); dom.status.textContent = "Контекст недоступен: таймаут 8 секунд. Повторите по кнопке.";
    }, 8000);
    pending = { controller, timer }; controls(); dom.status.textContent = `Загрузка контекста якоря ${request.source.id}…`;
    try {
      const route = withOccupancy ? "sweep-occupancy" : withIntercept ? "sweep-intercept" : withConclusion ? "observation-conclusion" : "sweep-context";
      const response = await fetch(`/api/v1/sessions/${encodeURIComponent(request.sessionId)}/${route}`, {
        method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json" }, cache: "no-store", signal: controller.signal, body,
      });
      if (current !== generation) { if (response.body?.cancel) cancelReader(response.body); return; }
      const received = await readPayload(response, controller, current);
      const payload = received?.payload;
      if (current !== generation) return;
      if (payload?.contract !== "openradioinspector-platform" || payload.contract_version !== 1) throw new Error("Неподдерживаемый контракт API");
      if (withConclusion) {
        const { windowData, conclusion } = validateConclusion(payload.data, request);
        render(windowData);
        renderConclusion(conclusion);
        conclusionJSON = received.dataJSON;
      } else {
        const data = validate(payload.data, request);
        const occupancy = withOccupancy ? validateOccupancy(data, request.threshold) : null;
        const intercept = withIntercept ? validateIntercept(data, request.durations) : null;
        render(data);
        if (occupancy) { renderOccupancy(data, occupancy); resultJSON = received.dataJSON; }
        if (intercept) { renderIntercept(data, intercept); interceptJSON = received.dataJSON; }
      }
      dom.status.textContent = "Окно ядра зафиксировано как снимок архива. Автоматический захват N1/N2 при обнаружении не реализован. Нет привязки к кандидатам, записи или команд прибору.";
    } catch (error) {
      if (current === generation) { discard(); dom.status.textContent = `Контекст недоступен: ${error.message}. Остальные панели продолжают работать.`; }
    } finally {
      window.clearTimeout(timer); if (current === generation) { pending = null; controls(); }
    }
  }
  dom.export?.addEventListener("click", exportResult);
  dom["intercept-export"]?.addEventListener("click", exportInterceptResult);
  dom["conclusion-export"]?.addEventListener("click", exportConclusionResult);
  dom["journal-export"]?.addEventListener("click", exportJournalResult);
  dom["period-export"]?.addEventListener("click", exportPeriodResult);
  dom["dossier-export"]?.addEventListener("click", exportDossierResult);
  dom["baseline-export"]?.addEventListener("click", exportBaselineResult);
  dom.run.addEventListener("click", () => load("context")); dom.clear.addEventListener("click", clear);
  dom["occupancy-run"].addEventListener("click", () => load("occupancy"));
  dom["intercept-run"]?.addEventListener("click", () => load("intercept"));
  dom["conclusion-run"]?.addEventListener("click", () => load("conclusion"));
  dom["journal-run"]?.addEventListener("click", loadJournal);
  dom["period-run"]?.addEventListener("click", loadPeriod);
  dom["dossier-run"]?.addEventListener("click", loadDossier);
  dom["baseline-run"]?.addEventListener("click", loadBaseline);
  for (const name of ["before", "after", "anchor", "threshold", "durations", "journal-from", "journal-until", "journal-gap", "dossier-frequency", "baseline-from", "baseline-until", "baseline-increase"]) dom[name]?.addEventListener(name === "anchor" ? "change" : "input", () => {
    if (name === "anchor") {
      const source = sweeps.find(item => item.id === dom.anchor.value);
      try { chosen = source ? clone(source) : (chosen?.id === dom.anchor.value ? chosen : null); } catch (_) { chosen = null; }
    }
    clear(); dom.status.textContent = "Выбор якоря или N1/N2 изменён. Загрузите новый контекст по кнопке.";
  });
  window.addEventListener("offline", () => setConnected(false));
  window.addEventListener("pagehide", () => { suspended = true; chosen = null; clear(); });
  window.addEventListener("pageshow", () => { suspended = false; controls(); });
  window.OpenRadioSweepContext = { update, setConnected };
  clear();
})();
