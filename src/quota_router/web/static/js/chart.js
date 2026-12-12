// Pure helpers for the usage history chart: the time axis (past range plus the next 7 days), its ticks, the
// series a selection shows, the upcoming resets drawn as vertical lines, and where their labels go. No DOM.

export const RANGE_SECONDS = { "5h": 5 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400 };
export const FUTURE_SECONDS = 7 * 86400;
export const ALL = "all";
// Past ranges shorter than the future get this share of the width, so 5h of readings aren't a sliver beside 7 days.
const SHORT_PAST_SHARE = 0.6;

export const TICK_GAP_PX = 48;
const HOUR = 3600;
const DAY = 86400;
// Tick steps in seconds, smallest first.
const STEPS = [HOUR, 2 * HOUR, 3 * HOUR, 6 * HOUR, 12 * HOUR, DAY, 2 * DAY, 3 * DAY, 4 * DAY, 7 * DAY, 14 * DAY];

export function seriesKey(s) {
  return `${s.provider}|${s.group ?? ""}`;
}

// The chart's time domain in seconds. `nowShare` is where "now" sits across the width (0..1): proportional when the
// past range is at least as long as the future, a fixed share for the short ranges.
export function timeDomain(range, nowSec) {
  const past = RANGE_SECONDS[range] ?? RANGE_SECONDS["7d"];
  const nowShare = past >= FUTURE_SECONDS ? past / (past + FUTURE_SECONDS) : SHORT_PAST_SHARE;
  return { min: nowSec - past, now: nowSec, max: nowSec + FUTURE_SECONDS, nowShare };
}

// Time (seconds) to a 0..1 position, linear within the past and within the future.
export function toUnit(d, t) {
  if (t <= d.now) return ((t - d.min) / (d.now - d.min)) * d.nowShare;
  return d.nowShare + ((t - d.now) / (d.max - d.now)) * (1 - d.nowShare);
}

export function fromUnit(d, u) {
  if (u <= d.nowShare) return d.min + (u / d.nowShare) * (d.now - d.min);
  return d.now + ((u - d.nowShare) / (1 - d.nowShare)) * (d.max - d.now);
}

// Local-time tick instants in [a, b] every `step` seconds: whole hours for sub-day steps, local midnights otherwise.
function ticksBetween(a, b, step) {
  const out = [];
  const d = new Date(a * 1000);
  if (step < DAY) {
    d.setMinutes(0, 0, 0);
    const hours = step / HOUR;
    while (d.getTime() / 1000 < a || d.getHours() % hours !== 0) d.setHours(d.getHours() + 1);
    for (; d.getTime() / 1000 <= b; d.setHours(d.getHours() + hours)) out.push(d.getTime() / 1000);
  } else {
    d.setHours(0, 0, 0, 0);
    if (d.getTime() / 1000 < a) d.setDate(d.getDate() + 1);
    for (; d.getTime() / 1000 <= b; d.setDate(d.getDate() + step / DAY)) out.push(d.getTime() / 1000);
  }
  return out;
}

function segmentTicks(a, b, widthPx, minGapPx) {
  if (widthPx <= 0 || b <= a) return [];
  const step = STEPS.find((s) => (s / (b - a)) * widthPx >= minGapPx) ?? STEPS.at(-1);
  return ticksBetween(a, b, step);
}

// Tick instants for a plot `widthPx` wide: "now", then each side's nice local times at least `minGapPx` apart, minus
// any too close to "now" or to the edges to keep their label clear.
export function timeTicks(d, widthPx, minGapPx = TICK_GAP_PX) {
  const pastPx = widthPx * d.nowShare;
  const ticks = [
    ...segmentTicks(d.min, d.now, pastPx, minGapPx),
    ...segmentTicks(d.now, d.max, widthPx - pastPx, minGapPx),
  ];
  const px = (t) => toUnit(d, t) * widthPx;
  const nowPx = px(d.now);
  const kept = ticks.filter((t) => {
    const x = px(t);
    return Math.abs(x - nowPx) >= minGapPx * 0.75 && x >= minGapPx / 3 && x <= widthPx - minGapPx / 3;
  });
  return [...kept, d.now].sort((a, b) => a - b);
}

// The series a selection shows: every series with readings for "all", else one provider pool's windows. Long
// windows come first in each pool, and pools keep the server's order.
export function selectSeries(all, key) {
  const list = (all ?? []).filter((s) => (key === ALL || seriesKey(s) === key) && (s.points ?? []).length);
  const order = [...new Set(list.map(seriesKey))];
  const long = (s) => s.window === "weekly" || s.window === "seven_day";
  return list.sort(
    (a, b) => order.indexOf(seriesKey(a)) - order.indexOf(seriesKey(b)) || Number(long(b)) - Number(long(a)),
  );
}

// The selector's options: "all" first, then one per provider pool in the server's order.
export function selectorKeys(all) {
  return [ALL, ...new Set((all ?? []).map(seriesKey))];
}

// Only the latest status can supply future markers. A stale report may still name a future deadline.
export function upcomingResets(providers, now) {
  const out = [];
  const seen = new Set();
  for (const p of providers ?? []) {
    if (p.status !== "ok" && p.status !== "stale") continue;
    for (const w of p.windows ?? []) {
      const t = Date.parse(w.resets_at) / 1000;
      if (!(t > now)) continue;
      const id = JSON.stringify([p.provider, w.group ?? null, w.name, t]);
      if (seen.has(id)) continue;
      seen.add(id);
      out.push({ t, provider: p.provider, group: w.group ?? null, window: w.name,
        iso: w.resets_at, stale: p.status === "stale" });
    }
  }
  return out.sort((a, b) => a.t - b.t);
}

// Places labels in rows. Each label offers candidate {left, right} boxes in preference order (right of its line,
// then left); labels are placed in the order given, most important first. A label takes the first row, and in it
// the first candidate, that clears every label already there by `gap`. Returns {row, box} per label, row -1 (not
// drawn; the tooltip and caption still name it) when no row has room.
export function labelRows(candidates, maxRows, gap = 4) {
  const rows = Array.from({ length: maxRows }, () => []);
  const clear = (placed, b) => placed.every((o) => b.left >= o.right + gap || b.right + gap <= o.left);
  return candidates.map((boxes) => {
    for (let r = 0; r < maxRows; r++) {
      const box = boxes.find((b) => clear(rows[r], b));
      if (box) {
        rows[r].push(box);
        return { row: r, box };
      }
    }
    return { row: -1, box: null };
  });
}

// The order upcoming resets claim label room: long windows first, then soonest first.
export function labelOrder(resets) {
  const long = (r) => r.window === "weekly" || r.window === "seven_day";
  return resets.map((r, i) => i).sort((a, b) => Number(long(resets[b])) - Number(long(resets[a])) || resets[a].t - resets[b].t);
}

// Nearby strokes share a dash cycle. Each keeps its true x coordinate and draws in a separate phase.
export function resetClusters(resets, xPos) {
  const clusters = [];
  for (const reset of resets) {
    const mark = { reset, x: xPos(reset.t) };
    const last = clusters.at(-1);
    if (last && mark.x - last.at(-1).x < 4) last.push(mark);
    else clusters.push([mark]);
  }
  return clusters;
}

// Nearby horizontal guides share a compact numeric label. The caption identifies each window's threshold.
export function stopLabels(entries, pxPerPoint, minGapPx = 16) {
  const names = new Map();
  for (const { stop, name } of entries) {
    if (stop > 100) continue;
    if (!names.has(stop)) names.set(stop, new Set());
    names.get(stop).add(name);
  }
  const stops = [...names.keys()].sort((a, b) => b - a);
  const groups = [];
  for (const stop of stops) {
    const last = groups.at(-1);
    if (last && (last.at - stop) * pxPerPoint < minGapPx) {
      last.parts.push(stop);
      last.at = stop;
    } else groups.push({ at: stop, parts: [stop] });
  }
  const fmt = (v) => `${Number.isInteger(v) ? v : v.toFixed(1)}%`;
  return {
    lines: stops,
    labels: groups.map((g) => ({
      stop: g.at,
      text: `stop ${g.parts.map((v) => `${[...names.get(v)].join(", ")} ${fmt(v)}`).join(" · ")}`,
      compact: `stop ${g.parts.map(fmt).join(" · ")}`,
    })),
  };
}
