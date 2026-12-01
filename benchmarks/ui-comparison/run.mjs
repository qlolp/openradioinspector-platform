import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import { fileURLToPath } from "node:url";
import { spawn, execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import http from "node:http";
import net from "node:net";
import assert from "node:assert/strict";
import { chromium } from "./playwright-core/index.mjs";

const root = path.dirname(fileURLToPath(import.meta.url));
const fixture = JSON.parse(fs.readFileSync(path.join(root, "fixture.json")));
const [corePath, output] = process.argv.slice(2);
if (!path.isAbsolute(corePath || "") || !output)
  throw Error("Supply absolute replay core path and new output directory");
fs.mkdirSync(output);
const work = fs.mkdtempSync(path.join(os.tmpdir(), "ori-ui-"));
const ready = path.join(work, "ready");
const core = spawn(
  corePath,
  [
    "--mode",
    "replay",
    "--host",
    "127.0.0.1",
    "--port",
    "0",
    "--ready-file",
    ready,
    "--data-dir",
    work,
  ],
  {
    stdio: [
      "ignore",
      "ignore",
      fs.openSync(path.join(output, "core.log"), "wx"),
    ],
  },
);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const sha = (file) =>
  createHash("sha256").update(fs.readFileSync(file)).digest("hex");
const result = {
  archive_sha256: fixture.archive_sha256,
  platform: os.platform(),
  cpu: os.cpus()[0].model,
  core_sha256: sha(corePath),
};
const session = "eval-crosscheck-a";
let epoch = Date.parse(fixture.packet.epoch_utc);
async function request(route, data) {
  const response = await fetch(
    origin + "/api/v1" + route,
    data
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data),
        }
      : {},
  );
  const body = await response.json();
  if (!response.ok) throw Error(route + " " + JSON.stringify(body));
  return body.data;
}
let origin;
const evidence = new Map();
function serve(arm) {
  const base = path.join(root, arm);
  const endpoint = new URL(origin);
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, "http://localhost");
    if (req.method !== "GET") {
      res.writeHead(405).end();
      return;
    }
    if (url.pathname.startsWith("/api/")) {
      const start = performance.now();
      const up = http.get(origin + req.url, (upstream) => {
        if (
          url.pathname.endsWith("/duty-evidence") &&
          url.searchParams.has("at") &&
          upstream.statusCode === 200
        ) {
          const chunks = [];
          upstream.on("data", (chunk) => chunks.push(chunk));
          upstream.on("end", () => {
            const { data } = JSON.parse(Buffer.concat(chunks));
            evidence.set(data.frequency_hz + "@" + Date.parse(data.as_of), {
              data,
              http_ms: performance.now() - start,
            });
          });
        }
        res.writeHead(upstream.statusCode, upstream.headers);
        upstream.pipe(res);
      });
      up.on("error", () => res.destroy());
      res.on("close", () => up.destroy());
      return;
    }
    const name = url.pathname.replace(/^\/modern\//, "") || "index.html";
    const local = path.resolve(base, name);
    if (!local.startsWith(base + path.sep) || !fs.existsSync(local)) {
      res.writeHead(404).end();
      return;
    }
    res.writeHead(200, {
      "Content-Type":
        { ".html": "text/html", ".js": "text/javascript", ".css": "text/css" }[
          path.extname(local)
        ] || "application/octet-stream",
    });
    fs.createReadStream(local).pipe(res);
  });
  server.on("upgrade", (req, client, head) => {
    if (!req.url.startsWith("/api/")) return client.destroy();
    const up = net.connect(+endpoint.port, endpoint.hostname, () => {
      const headers = { ...req.headers, host: endpoint.host, origin };
      up.write(
        "GET " +
          req.url +
          " HTTP/1.1\r\n" +
          Object.entries(headers)
            .map(([k, v]) => k + ": " + v)
            .join("\r\n") +
          "\r\n\r\n",
      );
      up.write(head);
      client.pipe(up);
      up.pipe(client);
    });
    up.on("error", () => client.destroy());
    client.on("error", () => up.destroy());
    client.on("close", () => up.destroy());
    up.on("close", () => client.destroy());
  });
  return server;
}
function rssTree(pid) {
  const table = execFileSync("ps", ["-A", "-o", "pid=,ppid=,rss="], {
    encoding: "utf8",
  })
    .trim()
    .split("\n")
    .map((row) => row.trim().split(/\s+/).map(Number));
  const ids = new Set([pid]);
  for (let size = 0; size !== ids.size;) {
    size = ids.size;
    for (const [child, parent] of table) if (ids.has(parent)) ids.add(child);
  }
  return table.reduce((sum, [id, , rss]) => sum + (ids.has(id) ? rss : 0), 0);
}
async function measureResources(server, browser, action) {
  const cdp = await browser.newBrowserCDPSession();
  const counts = {};
  const traceDone = new Promise((resolve) =>
    cdp.once("Tracing.tracingComplete", resolve),
  );
  cdp.on("Tracing.dataCollected", ({ value }) => {
    for (const event of value)
      if (["DrawFrame", "DroppedFrame"].includes(event.name))
        counts[event.name] = (counts[event.name] || 0) + 1;
  });
  const cpu = async () =>
    new Map(
      (await cdp.send("SystemInfo.getProcessInfo")).processInfo.map((p) => [
        p.id,
        p.cpuTime,
      ]),
    );
  let rss = rssTree(server.process().pid),
    samples = 1;
  const timer = setInterval(() => {
    rss = Math.max(rss, rssTree(server.process().pid));
    samples++;
  }, 250);
  try {
    await cdp.send("Tracing.start", {
      categories:
        "devtools.timeline,disabled-by-default-devtools.timeline.frame,benchmark,cc",
      transferMode: "ReportEvents",
    });
    const start = await cpu(),
      time = performance.now();
    await action();
    const end = await cpu(),
      seconds = (performance.now() - time) / 1000;
    await cdp.send("Tracing.end");
    await traceDone;
    const delta = [...end].reduce(
      (s, [id, t]) => s + t - (start.get(id) || 0),
      0,
    );
    return {
      seconds,
      cpu_percent: (100 * delta) / seconds,
      exited_processes: [...start.keys()].filter((id) => !end.has(id)).length,
      peak_sampled_tree_rss_kib: rss,
      rss_samples: samples,
      trace_draw_frame_events: counts.DrawFrame || 0,
      trace_dropped_frame_events: counts.DrawFrame
        ? counts.DroppedFrame || 0
        : null,
    };
  } finally {
    clearInterval(timer);
    await cdp.detach();
  }
}
async function armTiming(page, expected) {
  await page.evaluate((expected) => {
    window.studyPresentation = new Promise((resolve, reject) => {
      document.addEventListener(
        "click",
        (event) => {
          if (!event.isTrusted) return reject(Error("Untrusted interaction"));
          let wasReady = false;
          function tick() {
            const now = performance.now();
            if (now - event.timeStamp > 14000)
              return reject(
                Error("Presentation timeout " + JSON.stringify(expected)),
              );
            const label =
              document.querySelector(".duty-queue strong")?.innerText;
            const pos =
              document.querySelector(".duty-position")?.innerText || "";
            let ready;
            if (expected.original) {
              const raw = document.querySelector("dialog[open] pre")?.innerText;
              const v = raw && JSON.parse(raw);
              ready =
                v &&
                v.session_id === expected.session &&
                [
                  "id",
                  "stream_id",
                  "frequency_hz",
                  "level",
                  "frequencies_hz",
                  "levels",
                  "level_unit",
                ].every(
                  (k) =>
                    JSON.stringify(v[k]) ===
                    JSON.stringify(expected.original[k]),
                );
            } else
              ready =
                !!label &&
                pos.includes(expected.position) &&
                pos.includes(expected.hz.toLocaleString("en-US"));
            if (ready && wasReady)
              return resolve({ ms: now - event.timeStamp, label });
            wasReady = ready;
            requestAnimationFrame(tick);
          }
          requestAnimationFrame(tick);
        },
        { once: true, capture: true },
      );
    });
  }, expected);
}
async function compare(arm, live = false) {
  const endpoint = serve(arm);
  await new Promise((resolve) => endpoint.listen(0, "127.0.0.1", resolve));
  const server = await chromium.launchServer({
    executablePath:
      process.env.CHROME ||
      "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    headless: true,
    args: ["--disable-background-networking", "--disable-component-update"],
  });
  try {
    const browser = await chromium.connect(server.wsEndpoint());
    const page = await browser.newPage({
      viewport: { width: 1500, height: 1000 },
    });
    page.setDefaultTimeout(15000);
    const data = (result[live ? "live" : arm] = {
      assets: Object.fromEntries(
        fs
          .readdirSync(path.join(root, arm, "assets"))
          .map((f) => [f, sha(path.join(root, arm, "assets", f))]),
      ),
    });
    result.browser = browser.version();
    await page.addInitScript(() =>
      localStorage.setItem("ori-modern-locale", "en"),
    );
    const sessions = page.waitForResponse(
      (r) => new URL(r.url()).pathname === "/api/v1/sessions" && r.ok(),
    );
    await page.goto("http://127.0.0.1:" + endpoint.address().port + "/modern/");
    await page.getByTestId("legacy-compatibility-consent").check();
    await page.getByTestId("legacy-compatibility-continue").click();
    assert((await (await sessions).json()).data.some((s) => s.id === session));
    data.same_session = session;
    const tab = page.getByRole("button", {
      name: "Three-instrument desk",
      exact: true,
    });
    if (arm === "original") {
      await page
        .getByRole("button", { name: "Monitoring", exact: true })
        .waitFor();
      assert.equal(await tab.count(), 0);
      await page
        .getByRole("button", { name: "RF Explorer", exact: true })
        .click();
      await page
        .getByText("No RF Explorer sessions", { exact: true })
        .waitFor();
      data.tasks =
        "Unavailable for this three-stream, project-free session. RF Explorer accepts standalone sessions only.";
    } else {
      await tab.click();
      await page.locator("main select").first().selectOption(session);
      await page.locator(".duty-queue strong").waitFor();
    }
    if (live) {
      await streamShift(page, data);
      return;
    }
    data.idle_10s = await measureResources(server, browser, () => sleep(10000));
    if (arm === "pilot")
      data.review = await measureResources(server, browser, () =>
        review(page, data),
      );
  } finally {
    await server.close();
    endpoint.closeAllConnections();
    endpoint.close();
  }
}
// Follow latest during a paced, receive-only replay. Both builds subsequently read exactly
// these committed records. Relative source clocks and truth intervals use the fixture's epoch.
const burnIn = 78000;
function shiftClock() {
  const original = epoch;
  epoch = Date.now() + 18000 - burnIn;
  for (const v of [
    ...fixture.archive.sweeps,
    ...fixture.archive.observations,
  ]) {
    for (const k of ["started_at", "ended_at"])
      v.interval[k] = new Date(
        epoch + Date.parse(v.interval[k]) - original,
      ).toISOString();
  }
  result.replay_epoch_utc = new Date(epoch).toISOString();
  result.replayed_archive_sha256 = createHash("sha256")
    .update(JSON.stringify(fixture.archive))
    .digest("hex");
}
async function ingestRecords(records) {
  const sweeps = records.filter((r) => r.levels);
  for (let i = 0; i < sweeps.length; i += 50)
    await request("/sessions/" + session + "/sweeps/batch", {
      items: sweeps.slice(i, i + 50),
    });
  for (const r of records.filter((r) => !r.levels))
    await request("/sessions/" + session + "/observations", r);
}
async function streamShift(page, data) {
  const labels = fixture.packet.truth.filter((t) =>
    fixture.eligible_ids.includes(t.id),
  );
  assert(Date.now() < epoch + burnIn, "Browser startup missed playback start");
  await page.evaluate(
    ({ labels, epoch }) => {
      window.liveHits = {};
      let previous;
      function sample() {
        const assessment =
          document.querySelector(".duty-queue strong")?.innerText;
        const card = [...document.querySelectorAll(".duty-source")].find(
          (c) => c.querySelector("h3")?.innerText === "tinySA Ultra",
        );
        const pos = document.querySelector(".duty-position")?.innerText || "";
        const interval = card?.innerText.match(
          /(\d{4}-\d\d-\d\d [\d:.]+) UTC – (\d{4}-\d\d-\d\d [\d:.]+) UTC/,
        );
        let match;
        if (assessment === "Corroborated candidate" && interval) {
          const [a, b] = interval
            .slice(1)
            .map((s) => Date.parse(s.replace(" ", "T") + "Z") - epoch);
          match = labels.find(
            (t) =>
              a < t.end_ms &&
              b > t.start_ms &&
              pos.includes(t.hz.toLocaleString("en-US") + " Hz"),
          );
        }
        if (match && previous === match.id && !window.liveHits[match.id]) {
          window.liveHits[match.id] = {
            ms:
              performance.timeOrigin +
              performance.now() -
              (epoch + match.start_ms),
            window: interval[0],
            hz: match.hz,
          };
        }
        previous = match?.id;
        window.liveFrame = requestAnimationFrame(sample);
      }
      sample();
    },
    { labels, epoch },
  );
  const schedule = [...fixture.archive.sweeps, ...fixture.archive.observations]
    .filter((r) => Date.parse(r.interval.ended_at) > epoch + burnIn)
    .sort(
      (a, b) =>
        Date.parse(a.interval.ended_at) - Date.parse(b.interval.ended_at),
    );
  data.max_commit_lateness_ms = 0;
  for (const r of schedule) {
    const due = Date.parse(r.interval.ended_at);
    await sleep(Math.max(0, due - Date.now()));
    await ingestRecords([r]);
    data.max_commit_lateness_ms = Math.max(
      data.max_commit_lateness_ms,
      Date.now() - due,
    );
  }
  await sleep(3500);
  data.hits = await page.evaluate(() => {
    cancelAnimationFrame(window.liveFrame);
    return window.liveHits;
  });
  data.eligible_ids = fixture.eligible_ids;
  const times = Object.values(data.hits)
    .map((v) => v.ms)
    .sort((a, b) => a - b);
  data.p95_event_visible_ms = times.length
    ? times[Math.ceil(times.length * 0.95) - 1]
    : null;
}
async function review(page, data) {
  data.visits = [];
  data.opens = [];
  const originals = new Map(
    [...fixture.archive.sweeps, ...fixture.archive.observations].map((s) => [
      s.id,
      s,
    ]),
  );
  await page.evaluate(() =>
    document.addEventListener(
      "click",
      (e) => {
        if (e.isTrusted) window.lastClick = e.timeStamp;
      },
      true,
    ),
  );
  const apply = page.getByRole("button", { name: "Apply cursor", exact: true });
  for (const at of fixture.visits_ms)
    for (const hz of fixture.grid) {
      const iso = new Date(epoch + at).toISOString();
      await page.getByLabel("Cursor UTC", { exact: true }).fill(iso);
      await page
        .getByLabel("Cursor frequency (Hz)", { exact: true })
        .fill(String(hz));
      const key = hz + "@" + (epoch + at);
      const expectedPosition = iso.slice(0, -1).replace("T", " ") + "000 UTC";
      await armTiming(page, { position: expectedPosition, hz });
      await apply.click();
      const measured = await page.evaluate(() => window.studyPresentation);
      const { data: reply, http_ms } = evidence.get(key);
      const seen = measured.label.toLowerCase();
      assert.equal(seen, reply.classification.replaceAll("_", " "));
      const primary = reply.sources.find(
        (s) => s.stream_id === session + "-" + fixture.primary[hz],
      );
      const row = {
        hz,
        at_ms: at,
        baseline: primary.candidate === true,
        corroborated:
          seen === "corroborated candidate" && primary.candidate === true,
        http_ms,
        present_ms: measured.ms,
      };
      if (row.baseline) {
        row.source_start_ms = Date.parse(primary.interval.started_at) - epoch;
        row.source_end_ms = Date.parse(primary.interval.ended_at) - epoch;
      }
      data.visits.push(row);
      if (row.corroborated) {
        for (const source of reply.sources.filter((s) => s.source_id)) {
          const expected = originals.get(source.source_id);
          assert(expected);
          await armTiming(page, { original: expected, session });
          await page
            .getByRole("button", {
              name: "Open original · " + source.device,
              exact: true,
            })
            .click();
          const raw = page.locator("dialog[open] pre");
          await raw.waitFor();
          const actual = JSON.parse(await raw.innerText());
          assert.equal(actual.session_id, session);
          for (const key of [
            "id",
            "stream_id",
            "frequency_hz",
            "level",
            "frequencies_hz",
            "levels",
            "level_unit",
          ])
            assert.deepEqual(actual[key], expected[key]);
          if (expected.metadata?.observed_frequency_hz !== undefined)
            assert.equal(
              actual.metadata.observed_frequency_hz,
              expected.metadata.observed_frequency_hz,
            );
          data.opens.push({
            id: actual.id,
            ms: (await page.evaluate(() => window.studyPresentation)).ms,
          });
          await page.keyboard.press("Escape");
          await raw.waitFor({ state: "detached" });
        }
      }
    }
  const times = data.opens.map((v) => v.ms).sort((a, b) => a - b);
  data.open_p95_ms = times[Math.ceil(0.95 * times.length) - 1];
}
try {
  for (
    let i = 0;
    i < 300 && !fs.existsSync(ready) && core.exitCode === null;
    i++
  )
    await sleep(100);
  origin = fs.readFileSync(ready, "utf8").trim();
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
  await request("/sessions", { ...fixture.session, id: session });
  shiftClock();
  await ingestRecords(
    [...fixture.archive.sweeps, ...fixture.archive.observations].filter(
      (r) => Date.parse(r.interval.ended_at) <= epoch + burnIn,
    ),
  );
  await compare("pilot", true);
  for (const arm of ["original", "pilot"]) await compare(arm);
  const receipt = path.join(output, "comparison.json");
  fs.writeFileSync(receipt, JSON.stringify(result, null, 2));
  const score = execFileSync(
    process.env.PYTHON || "python3",
    [path.join(root, "score.py"), path.join(root, "fixture.json"), receipt],
    { encoding: "utf8" },
  );
  fs.writeFileSync(path.join(output, "score.json"), score);
  console.log(score);
} catch (error) {
  fs.writeFileSync(
    path.join(output, "partial.json"),
    JSON.stringify(result, null, 2),
  );
  throw error;
} finally {
  core.kill("SIGTERM");
}
