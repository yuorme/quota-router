// "Usage history" card: one uPlot chart of every quota (or one pool) over the past range and the next 7 days, with
// "now" and each upcoming window reset marked, plus the Codex credits balance chart.

import {
  ALL,
  FUTURE_SECONDS,
  RANGE_SECONDS,
  TICK_GAP_PX,
  fromUnit,
  labelOrder,
  labelRows,
  resetClusters,
  selectSeries,
  selectorKeys,
  seriesKey,
  stopLabels,
  timeDomain,
  timeTicks,
  toUnit,
  upcomingResets,
} from "./chart.js";
import {
  countdown,
  cssVar,
  duration,
  el,
  isLongWindow,
  localDateTime,
  nowMs,
  number,
  parseTime,
  pct,
  providerColor,
  providerName,
  snapshotMs,
  sourceName,
  swatch,
  windowLabel,
} from "./fmt.js";
import { stopAt } from "./now.js";

const MAX_RESET_LINES = 10; // more past resets than this (five-hour windows over a week) is noise
const LABEL_ROWS = 4;

let main = null;
let credits = null;
let observer = null;
let current = { data: null, range: "7d", key: ALL, status: null, windows: { "5h": false, "7d": true } };

// The 7D toggle governs the weekly windows and the 5H toggle the five-hour one. Any other window has no toggle.
function windowShown(w) {
  if (isLongWindow(w)) return current.windows["7d"];
  if (w === "five_hour") return current.windows["5h"];
  return true;
}

// A five-hour window draws in a lighter shade of its pool's hue; the 7D lines keep the pool color.
function seriesColor(s) {
  return providerColor(s.provider, s.group, s.window === "five_hour");
}

function seriesName(s) {
  return `${sourceName(s.provider, s.group)} ${windowLabel(s.window)}`;
}

function alpha(color, a) {
  const m = /^#([0-9a-f]{6})$/i.exec(color);
  if (!m) return color;
  const n = Number.parseInt(m[1], 16);
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

function chartSize(node, small) {
  const width = Math.max(260, Math.floor(node.clientWidth || node.parentElement.clientWidth || 320));
  const height = small ? 150 : width < 500 ? 240 : 280;
  return { width, height };
}

function axisStyle() {
  const ink = cssVar("--ink-2");
  const grid = cssVar("--grid");
  return {
    stroke: ink,
    grid: { stroke: grid, width: 1 },
    ticks: { stroke: grid, width: 1, size: 4 },
    font: "12px system-ui, -apple-system, sans-serif",
  };
}

function alignSeries(list) {
  const times = new Set();
  for (const s of list) for (const [t] of s.points) times.add(parseTime(t) / 1000);
  const xs = [...times].filter(Number.isFinite).sort((a, b) => a - b);
  const index = new Map(xs.map((x, i) => [x, i]));
  const ys = list.map((s) => {
    // uPlot skips undefined alignment slots and breaks the trace at an explicit null reading.
    const col = new Array(xs.length).fill(undefined);
    for (const [t, v] of s.points) {
      const i = index.get(parseTime(t) / 1000);
      if (i !== undefined) col[i] = v;
    }
    return col;
  });
  return [xs, ...ys];
}

function drawLabel(ctx, text, x, y, align, color, dpr, minY = 0) {
  ctx.font = `600 ${11 * dpr}px system-ui, -apple-system, sans-serif`;
  // Too close to the top of the plot: put the label under the line instead.
  if (y - 14 * dpr < minY) y += 16 * dpr;
  ctx.textAlign = align;
  ctx.textBaseline = "bottom";
  const w = ctx.measureText(text).width;
  const pad = 3 * dpr;
  const left = align === "right" ? x - w - pad : x - pad;
  ctx.fillStyle = alpha(cssVar("--surface"), 0.85);
  ctx.fillRect(left, y - 14 * dpr, w + 2 * pad, 14 * dpr);
  ctx.fillStyle = color;
  ctx.fillText(text, x, y - 2 * dpr);
}

function resetText(r) {
  return `${seriesName(r)} ${r.stale ? "last reported reset" : "resets"} ${localDateTime(r.iso)} (${countdown(r.iso)})`;
}

// Hovering near an upcoming reset line names it (the canvas labels can run out of room).
function tooltipPlugin(upcoming) {
  let tip = null;
  return {
    hooks: {
      ready: [
        (u) => {
          tip = el("div", { class: "chart-tip", attrs: { "aria-hidden": "true" } });
          tip.hidden = true;
          u.over.append(tip);
        },
      ],
      setCursor: [
        (u) => {
          if (!tip) return;
          const x = u.cursor.left;
          const hits = x >= 0 ? upcoming.filter((r) => Math.abs(u.valToPos(r.t, "x") - x) <= 8) : [];
          tip.hidden = !hits.length;
          if (!hits.length) return;
          tip.replaceChildren(...hits.map((r) =>
            el("div", {}, swatch(r.provider, r.group, r.window === "five_hour"), resetText(r))));
          tip.style.left = `${Math.max(0, Math.min(x + 6, u.over.clientWidth - tip.offsetWidth))}px`;
        },
      ],
    },
  };
}

function overlayPlugin(list, domain, upcoming) {
  return {
    hooks: {
      // The future (after now) on a faint band under the series.
      drawAxes: [
        (u) => {
          const { ctx } = u;
          const { left, top, width, height } = u.bbox;
          const nowX = u.valToPos(domain.now, "x", true);
          ctx.save();
          ctx.fillStyle = alpha(cssVar("--grid"), 0.35);
          ctx.fillRect(nowX, top, left + width - nowX, height);
          ctx.restore();
        },
      ],
      draw: [
        (u) => {
          const { ctx } = u;
          const dpr = devicePixelRatio || 1;
          const { left, top, width, height } = u.bbox;
          ctx.save();
          ctx.beginPath();
          ctx.rect(left, top, width, height);
          ctx.clip();

          // Observed past resets: thin solid vertical lines in the series color.
          list.forEach((s) => {
            const resets = s.resets ?? [];
            if (!resets.length || resets.length > MAX_RESET_LINES) return;
            ctx.strokeStyle = alpha(seriesColor(s), isLongWindow(s.window) ? 0.7 : 0.4);
            ctx.lineWidth = 1 * dpr;
            ctx.setLineDash([]);
            for (const r of resets) {
              const x = u.valToPos(parseTime(r) / 1000, "x", true);
              ctx.beginPath();
              ctx.moveTo(x, top);
              ctx.lineTo(x, top + height);
              ctx.stroke();
            }
          });

          // Now: a solid line in ink.
          const nowX = u.valToPos(domain.now, "x", true);
          ctx.strokeStyle = cssVar("--ink");
          ctx.lineWidth = 1.5 * dpr;
          ctx.setLineDash([]);
          ctx.beginPath();
          ctx.moveTo(nowX, top);
          ctx.lineTo(nowX, top + height);
          ctx.stroke();

          // Upcoming resets: dashed vertical lines in the series color, labelled near the bottom in rows.
          const boxes = [];
          ctx.font = `600 ${11 * dpr}px system-ui, -apple-system, sans-serif`;
          const clusters = resetClusters(upcoming, (t) => u.valToPos(t, "x"));
          for (const cluster of clusters) {
            cluster.forEach(({ reset: r }, i) => {
              const x = u.valToPos(r.t, "x", true);
              ctx.strokeStyle = seriesColor(r);
              ctx.lineWidth = (cluster.length > 1 || isLongWindow(r.window) ? 2.5 : 1.5) * dpr;
              ctx.setLineDash([6 * dpr, (10 * cluster.length - 6) * dpr]);
              ctx.lineDashOffset = -10 * i * dpr;
              ctx.beginPath();
              ctx.moveTo(x, top);
              ctx.lineTo(x, top + height);
              ctx.stroke();
            });
          }
          ctx.lineDashOffset = 0;
          for (const r of upcoming) {
            const x = u.valToPos(r.t, "x", true);
            const w = ctx.measureText(seriesName(r)).width + 13 * dpr;
            const right = { left: x + 3 * dpr, right: x + 3 * dpr + w };
            const leftBox = { left: x - 3 * dpr - w, right: x - 3 * dpr };
            const fits = (b) => b.left >= left && b.right <= left + width;
            boxes.push([right, leftBox].filter(fits));
          }
          ctx.setLineDash([]);
          const order = labelOrder(upcoming);
          labelRows(
            order.map((i) => boxes[i]),
            LABEL_ROWS,
            4 * dpr,
          ).forEach(({ row, box: b }, k) => {
            if (row < 0) return;
            const r = upcoming[order[k]];
            const h = 15 * dpr;
            const y = top + height - 4 * dpr - (row + 1) * h - row * 2 * dpr;
            ctx.fillStyle = alpha(cssVar("--surface"), 0.9);
            ctx.fillRect(b.left, y, b.right - b.left, h);
            // The color chip sits on the side nearest the line.
            const flipped = b.right <= u.valToPos(r.t, "x", true);
            ctx.fillStyle = seriesColor(r);
            ctx.fillRect(flipped ? b.right - 9 * dpr : b.left + 3 * dpr, y + 3 * dpr, 6 * dpr, h - 6 * dpr);
            ctx.fillStyle = cssVar("--ink-2");
            ctx.textAlign = "left";
            ctx.textBaseline = "middle";
            ctx.fillText(seriesName(r), flipped ? b.left + 3 * dpr : b.left + 12 * dpr, y + h / 2);
          });

          // stop_at guides: dashed horizontal lines in muted ink; nearby stops share a label.
          const ink = cssVar("--ink-2");
          const guides = stopLabels(
            list
              .map((s) => ({
                stop: s.stop,
                name: `${providerName(s.provider)} ${windowLabel(s.window)}`,
              }))
              .filter((g) => g.stop !== null),
            height / dpr / 100,
          );
          for (const stop of guides.lines) {
            const y = u.valToPos(stop, "y", true);
            ctx.strokeStyle = ink;
            ctx.lineWidth = 1 * dpr;
            ctx.setLineDash([4 * dpr, 4 * dpr]);
            ctx.beginPath();
            ctx.moveTo(left, y);
            ctx.lineTo(left + width, y);
            ctx.stroke();
          }
          ctx.setLineDash([]);
          guides.labels.forEach((g, i) => {
            const y = u.valToPos(g.stop, "y", true);
            const onRight = i % 2 === 0;
            const label = ctx.measureText(g.text).width + 8 * dpr <= width ? g.text : g.compact;
            drawLabel(ctx, label, onRight ? left + width - 4 * dpr : left + 4 * dpr, y, onRight ? "right" : "left", ink, dpr, top);
          });

          // Projection: dashed segment from the latest reading toward the reset, labelled at its visible end.
          list.forEach((s) => {
            const p = s.projection;
            if (!p?.from || !p?.to) return;
            const t0 = parseTime(p.from[0]) / 1000;
            const t1 = parseTime(p.to[0]) / 1000;
            const end = Math.min(t1, domain.max);
            const yAt = (t) => u.valToPos(p.from[1] + (p.to[1] - p.from[1]) * (t - t0) / (t1 - t0), "y", true);
            const xEnd = u.valToPos(end, "x", true);
            const yEnd = yAt(end);
            const color = seriesColor(s);
            ctx.strokeStyle = color;
            ctx.lineWidth = 2 * dpr;
            ctx.setLineDash([6 * dpr, 4 * dpr]);
            ctx.beginPath();
            ctx.moveTo(u.valToPos(t0, "x", true), yAt(t0));
            if (t0 < domain.now && domain.now < end) ctx.lineTo(nowX, yAt(domain.now));
            ctx.lineTo(xEnd, yEnd);
            ctx.stroke();
            ctx.setLineDash([]);
            const text = `${pct(p.to[1])} at reset`;
            drawLabel(ctx, text, xEnd, Math.max(top + 16 * dpr, yEnd - 4 * dpr), "right", cssVar("--ink"), dpr);
          });
          ctx.restore();
        },
      ],
    },
  };
}

function tickLabel(t, domain, step) {
  if (t === domain.now) return domain.now - domain.min < FUTURE_SECONDS ? "now*" : "now";
  const d = new Date(t * 1000);
  if (d.getHours() === 0 && d.getMinutes() === 0) return dayFmt.format(d);
  return step >= 86400 ? dayFmt.format(d) : hourFmt.format(d);
}

const dayFmt = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric" });
const hourFmt = new Intl.DateTimeFormat(undefined, { hour: "numeric" });

function buildMain(node, list, range, domain, upcoming) {
  const span = RANGE_SECONDS[range] ?? RANGE_SECONDS["7d"];
  const aligned = list.length ? alignSeries(list) : [[domain.min, domain.max]];
  const series = [
    {
      label: "Time",
      value: (_u, v) => (v === null || v === undefined ? "–" : localDateTime(new Date(v * 1000).toISOString())),
    },
    ...list.map((s) => {
      const color = seriesColor(s);
      const long = isLongWindow(s.window);
      return {
        label: current.key === ALL ? seriesName(s) : windowLabel(s.window),
        // Over a week or more the five-hour sawtooth recedes so the weekly trend reads first.
        stroke: color,
        width: long ? 2 : span > 86400 ? 1 : 1.5,
        spanGaps: false,
        points: { show: false },
        value: (_u, v) => (v === null || v === undefined ? "–" : pct(v, 1)),
      };
    }),
  ];
  const ax = axisStyle();
  const opts = {
    ...chartSize(node, false),
    series,
    scales: {
      x: {
        time: false,
        distr: 100,
        fwd: (t) => toUnit(domain, t),
        bwd: (v) => fromUnit(domain, v),
        range: () => [domain.min, domain.max],
      },
      y: { range: [0, 100] },
    },
    axes: [
      {
        ...ax,
        splits: (u) => timeTicks(domain, u.bbox.width / (devicePixelRatio || 1)),
        // Keep every tick: uPlot's default filter drops values that aren't multiples of its own step.
        filter: (_u, splits) => splits,
        values: (u, vals) => {
          const w = u.bbox.width / (devicePixelRatio || 1);
          // The step each side of now used, so sub-day ticks read as hours and longer ones as days.
          return vals.map((t) => {
            if (t === null || t === undefined) return "";
            const side = t <= domain.now ? domain.now - domain.min : FUTURE_SECONDS;
            const sidePx = t <= domain.now ? w * domain.nowShare : w * (1 - domain.nowShare);
            return tickLabel(t, domain, (side / Math.max(1, sidePx)) * TICK_GAP_PX);
          });
        },
      },
      { ...ax, size: 44, values: (_u, vals) => vals.map((v) => `${v}%`), splits: () => [0, 25, 50, 75, 100] },
    ],
    legend: { show: true, live: true },
    cursor: { drag: { x: false, y: false }, points: { size: 8 } },
    plugins: [overlayPlugin(list, domain, upcoming), tooltipPlugin(upcoming)],
  };
  return new window.uPlot(opts, aligned, node);
}

function buildCredits(node, points, range, data) {
  const span = RANGE_SECONDS[range] ?? RANGE_SECONDS["7d"];
  const now = (parseTime(data.now) ?? nowMs()) / 1000;
  const xs = points.map(([t]) => parseTime(t) / 1000);
  const ys = points.map(([, v]) => Number(v));
  const ax = axisStyle();
  const color = providerColor("codex");
  const opts = {
    ...chartSize(node, true),
    series: [
      {},
      {
        label: "Balance",
        stroke: color,
        width: 2,
        fill: alpha(color, 0.12),
        points: { show: false },
        value: (_u, v) => (v === null || v === undefined ? "–" : number(v, 2)),
      },
    ],
    scales: { x: { time: true, range: () => [now - span, now] } },
    axes: [
      { ...ax, space: 60 },
      { ...ax, size: 56, values: (_u, vals) => vals.map((v) => number(v, 0)) },
    ],
    legend: { show: true, live: true },
    cursor: { drag: { x: false, y: false }, points: { size: 8 } },
  };
  return new window.uPlot(opts, [xs, ys], node);
}

function destroy() {
  main?.destroy();
  credits?.destroy();
  main = null;
  credits = null;
}

function renderSelectors(all) {
  const box = document.getElementById("history-providers");
  const keys = selectorKeys(all);
  if (!keys.includes(current.key)) current.key = ALL;
  const focused = document.activeElement;
  const focusedKey = focused?.parentNode === box ? focused.getAttribute("data-key") : null;
  box.replaceChildren(
    ...keys.map((k) => {
      const rep = all.find((s) => seriesKey(s) === k);
      return el(
        "button",
        {
          class: "chip",
          attrs: { type: "button", role: "radio", "aria-checked": String(k === current.key), "data-key": k },
          on: {
            click: () => {
              current.key = k;
              draw();
            },
          },
        },
        rep ? swatch(rep.provider, rep.group) : null,
        rep ? sourceName(rep.provider, rep.group) : "All quotas",
      );
    }),
  );
  if (focusedKey !== null) {
    const key = keys.includes(focusedKey) ? focusedKey : current.key;
    box.childNodes[keys.indexOf(key)].focus({ preventScroll: true });
  }
}

function caption(list, upcoming, range) {
  const shortRange = range === "5h" || range === "24h";
  const parts = [shortRange
    ? `* The time scale changes at the solid now line. The left shows the past ${range} and the right shows the next 7 days`
    : "The solid line marks now"];
  if (!list.length) parts.push("No readings in this range yet");
  for (const s of list) {
    const last = s.points.at(-1);
    const stop = s.stop;
    parts.push(`${seriesName(s)} last read ${pct(last[1])} at ${localDateTime(last[0])}` +
      (stop !== null && stop <= 100 ? ` (stop at ${stop}%)` : ""));
    if (s.projection) {
      const hrs = Number(s.projection.basis_hours);
      parts.push(
        `Projection (display only): at the pace of the last ${Number.isFinite(hrs) ? duration(hrs * 3600000) : "readings"}, ` +
          `${seriesName(s)} reaches ${pct(s.projection.to[1])} at its reset`,
      );
    }
  }
  parts.push(upcoming.length
    ? `Dashed vertical lines mark the resets in the next 7 days: ${upcoming.map(resetText).join("; ")}`
    : "No reported resets in the next 7 days");
  return `${parts.join(". ")}.`;
}

function draw() {
  destroy();
  const data = current.data;
  const chartNode = document.getElementById("history-chart");
  const cap = document.getElementById("history-caption");
  const creditsFig = document.getElementById("credits-fig");
  const creditsNode = document.getElementById("credits-chart");
  chartNode.replaceChildren();
  creditsNode.replaceChildren();
  for (const b of document.querySelectorAll("#history-windows [data-window]")) {
    b.setAttribute("aria-pressed", String(Boolean(current.windows[b.dataset.window])));
  }
  if (!data || !window.uPlot) {
    chartNode.append(el("div", { class: "chart-empty", text: data ? "Chart library failed to load." : "Loading…" }));
    return;
  }
  const all = data.series ?? [];
  const status = current.status;
  const domain = timeDomain(current.range, snapshotMs() / 1000);
  const reported = upcomingResets(status?.providers, domain.now);
  const resets = reported.filter((r) => r.t <= domain.max);
  renderSelectors([...all, ...resets]);
  for (const b of document.querySelectorAll("#history-ranges [data-range]")) {
    b.setAttribute("aria-checked", String(b.dataset.range === current.range));
  }
  const upcoming = resets.filter((r) =>
    (current.key === ALL || seriesKey(r) === current.key) && windowShown(r.window));
  const selected = selectSeries(all, current.key);
  const list = selected.filter((s) => windowShown(s.window)).map((series) => {
    const report = status?.providers?.find((p) => p.provider === series.provider);
    const reading = report?.windows?.find(
      (w) => w.name === series.window && (w.group ?? null) === (series.group ?? null),
    );
    const s = { ...series, stop: stopAt(reading) };
    // A new status may arrive before the matching history response.
    if (!s.projection) return s;
    const start = parseTime(s.projection.from[0]) / 1000;
    const end = parseTime(s.projection.to[0]) / 1000;
    // History drops fractional seconds, while the status deadline retains vendor precision.
    const matches = reported.some((r) => r.provider === s.provider && r.group === (s.group ?? null) &&
      r.window === s.window && Math.floor(r.t) === end);
    return start < end && matches ? s : { ...s, projection: null };
  });
  if (!list.length && !upcoming.length) {
    const none = !current.windows["5h"] && !current.windows["7d"];
    const hidden = none ? "5H and 7D are hidden" : current.windows["5h"] ? "7D is hidden" : "5H is hidden";
    const text = none || selected.length
      ? `${hidden}. Turn on a hidden window to show usage.`
      : "No readings in this range yet.";
    chartNode.setAttribute("aria-label", text);
    chartNode.append(el("div", { class: "chart-empty", text }));
    cap.textContent = "";
  } else {
    const pool = list[0] ?? upcoming[0];
    const name = current.key === ALL ? "All quotas" : sourceName(pool.provider, pool.group);
    chartNode.setAttribute("aria-label", `${name}: usage over the last ${current.range} and resets over the next 7 days`);
    main = buildMain(chartNode, list, current.range, domain, upcoming);
    cap.textContent = caption(list, upcoming, current.range);
  }

  const cr = (data.credits ?? []).find((c) => c.provider === "codex" && (c.points ?? []).length);
  creditsFig.hidden = !cr;
  if (cr) {
    credits = buildCredits(creditsNode, cr.points, current.range, data);
    const first = cr.points[0][1];
    const [observedAt, last] = cr.points.at(-1);
    document.getElementById("credits-caption").textContent =
      `Balance ${number(last, 2)} at ${localDateTime(observedAt)}; ${number(first - last, 2)} spent over the last ${current.range}.`;
  }
}

function resize() {
  const chartNode = document.getElementById("history-chart");
  if (main) main.setSize(chartSize(chartNode, false));
  const creditsNode = document.getElementById("credits-chart");
  if (credits) credits.setSize(chartSize(creditsNode, true));
}

export function initHistory(onRange) {
  for (const b of document.querySelectorAll("#history-ranges [data-range]")) {
    b.addEventListener("click", () => onRange(b.dataset.range));
  }
  for (const b of document.querySelectorAll("#history-windows [data-window]")) {
    b.addEventListener("click", () => {
      const w = b.dataset.window;
      if (!Object.hasOwn(current.windows, w)) return;
      current.windows[w] = !current.windows[w];
      draw();
    });
  }
  let pending = 0;
  observer = new ResizeObserver(() => {
    cancelAnimationFrame(pending);
    pending = requestAnimationFrame(resize);
  });
  observer.observe(document.getElementById("history"));
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => draw());
  return current.range;
}

export function renderHistory(data, status) {
  current.data = data;
  current.range = data.range;
  current.status = status;
  draw();
}

export function historyRange() {
  return current.range;
}
