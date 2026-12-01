import test from "node:test";
import assert from "node:assert/strict";
import { observeLive } from "./live-observer.mjs";

test("count first confirmed presentation, on an exact frequency within the labeled interval", () => {
  const epoch = Date.UTC(2026, 0, 1);
  const labels = [
    { id: "eligible", hz: 124000000, start_ms: 1000, end_ms: 2000 },
  ];
  const stamp = (ms) =>
    new Date(epoch + ms).toISOString().replace("T", " ").replace("Z", " UTC");
  let now = 2100,
    next,
    hz = 1124000000,
    verdict = "Corroborated candidate";
  let interval = [1000, 1600];
  globalThis.window = {};
  globalThis.performance = { timeOrigin: epoch, now: () => now };
  globalThis.requestAnimationFrame = (callback) => {
    next = callback;
    return 1;
  };
  globalThis.document = {
    querySelector: (key) => ({
      innerText: key.includes("queue")
        ? verdict
        : hz.toLocaleString("en-US") + " Hz " + stamp(now),
    }),
    querySelectorAll: () => [
      {
        querySelector: () => ({ innerText: "tinySA Ultra" }),
        innerText: interval.map(stamp).join(" – "),
      },
    ],
  };
  observeLive({ labels, epoch });
  next(); // Wrong frequency has the expected frequency as a suffix.
  hz = labels[0].hz;
  interval = [2000, 2600];
  next();
  next(); // Touching the endpoint alone supplies no coverage.
  interval = [1000, 1600];
  next();
  verdict = "Observed";
  next(); // A transient candidate did not survive two frames.
  verdict = "Corroborated candidate";
  next();
  assert.deepEqual(window.liveHits, {});
  now = 2200;
  next();
  assert.equal(window.liveHits.eligible.ms, 1200);
  now = 3200;
  next(); // A continuing episode must retain its first presentation time.
  assert.equal(window.liveHits.eligible.ms, 1200);
});
