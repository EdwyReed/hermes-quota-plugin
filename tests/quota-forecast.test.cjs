"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const { renderWidget } = require("./widget_renderer.cjs");

const HOUR = 3600_000;
const now = Date.now();
const at = (hours) => new Date(now + hours * HOUR).toISOString();

function windowWith(forecast, reset = at(4), label = "Today") {
  return { label, reset_at: reset, used_percent: 66, forecast };
}
function render(windows, mode = "dense") {
  return renderWidget({ id: "nous", component: "row", provider: { windows }, mode });
}
function markers(node) {
  if (!node || typeof node !== "object") return [];
  if (Array.isArray(node)) return node.flatMap(markers);
  return [...(node.props?.["data-forecast"] ? [node.props] : []), ...markers(node.props?.children)];
}

const observation = {
  observed_at: at(-1 / 12), rate_percent_per_hour: 2, span_hours: 2.5,
  pace_unit: "hour", safe_rate_per_hour: 8.33,
};

for (const [left, verdict, color, shown] of [
  [11, "fits", "green", 11], [10.01, "fits", "green", ">10"],
  [10, "tight", "yellow", 10], [1, "tight", "yellow", 1], [0.25, "tight", "yellow", "<1"],
  [0, "exceeds", "red", 0],
]) {
  test(`inline marker: ${left}% at reset is ${verdict}`, () => {
    const w = windowWith({
      ...observation, projected_remaining: left, verdict,
      rate_percent_per_hour: 8, local_rate_percent_per_hour: 999, confidence: "high",
      hours_to_zero: verdict === "exceeds" ? 0.75 : null,
    });
    for (const mode of ["dense", "clean"]) {
      const [m] = markers(render([w], mode));
      assert.equal(m.children, `→ ${shown}% (8.0%/h)`);
      assert.equal(m.style.color, `var(--ui-${color})`);
      assert.match(m.title, /Pace measured over: 2h 30m/);
      assert.match(m.title, /Safe pace to reset: 8\.33%\/h/);
      assert.match(m.title, /Last reading: .*\d{2}:\d{2}/);
      assert.equal(/full in ~(39|40)m/.test(m.title), verdict === "exceeds");
      assert.doesNotMatch(m.title, /confidence|high|999/);
    }
  });
}

test("weekly marker uses the same secant in per-day units, even near reset", () => {
  const [m] = markers(render([windowWith({
    ...observation, projected_remaining: 20, rate_percent_per_hour: 0.125,
    pace_unit: "day", verdict: "fits",
  }, at(1), "This week")]));
  assert.equal(m.children, "→ 20% (3.0%/d)");
});

test("a stale, future, resetless, expired or legacy forecast cannot render", () => {
  const f = { ...observation, projected_remaining: 20, verdict: "fits" };
  const tree = render([
    windowWith({ ...f, observed_at: at(-0.51) }), windowWith({ ...f, observed_at: at(1) }),
    windowWith(f, null), windowWith(f, at(-0.01)), windowWith(null),
    windowWith({ projected_percent: 80, local_rate_percent_per_hour: 1, verdict: "fits" }),
  ]);
  assert.deepEqual(markers(tree), []);
});