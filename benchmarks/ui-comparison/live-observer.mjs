export function observeLive({ labels, epoch }) {
  window.liveHits = {};
  let previous;
  function sample() {
    const assessment = document.querySelector(".duty-queue strong")?.innerText;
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
          pos.split(" Hz")[0].trim() === t.hz.toLocaleString("en-US"),
      );
    }
    if (match && previous === match.id && !window.liveHits[match.id]) {
      window.liveHits[match.id] = {
        ms:
          performance.timeOrigin + performance.now() - (epoch + match.start_ms),
        window: interval[0],
        hz: match.hz,
      };
    }
    previous = match?.id;
    window.liveFrame = requestAnimationFrame(sample);
  }
  sample();
}
