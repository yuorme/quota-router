// "Usage history" card: one uPlot chart per provider or pool, plus the Codex credits balance chart.

import {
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
  swatch,
  windowLabel,
  windowShort,
} from "./fmt.js";
import { stopAt } from "./now.js";

const RANGE_SECONDS = { "5h": 5 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400 };
const MAX_RESET_LINES = 10; // more than this many (five-hour windows over a week) is noise

let main = null;
let credits = null;
let observer = null;
let current = { data: null, range: "7d", key: null, settings: null };

function seriesKey(s) {
  return `${s.provider}|${s.group ?? ""}`;
}

function selectorLabel(s, all) {
  const sameProvider = all.filter((x) => x.provider === s.provider);
  const groups = new Set(sameProvider.map((x) => x.group ?? ""));
  if (groups.size > 1 && s.group) return `${providerName(s.provider)} · ${s.group}`;
  return providerName(s.provider);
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
    const col = new Array(xs.length).fill(null);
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

function overlayPlugin(list, settings) {
  return {
    hooks: {
      draw: [
        (u) => {
          const { ctx } = u;
          const dpr = devicePixelRatio || 1;
          const { left, top, width, height } = u.bbox;
          ctx.save();
          ctx.beginPath();
          ctx.rect(left, top, width, height);
          ctx.clip();

          // Reset instants: thin vertical lines in the series color.
          list.forEach((s) => {
            const resets = s.resets ?? [];
            if (!resets.length || resets.length > MAX_RESET_LINES) return;
            ctx.strokeStyle = alpha(providerColor(s.provider), isLongWindow(s.window) ? 0.7 : 0.4);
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

          // stop_at guides: dashed horizontal lines in muted ink.
          const ink = cssVar("--ink-2");
          const seen = new Map();
          list.forEach((s) => {
            const stop = stopAt(settings, s.provider, s.window);
            if (stop > 100) return;
            const label = seen.has(stop) ? `${seen.get(stop)}, ${windowShort(s.window)}` : `stop ${windowShort(s.window)}`;
            seen.set(stop, label);
          });
          let i = 0;
          for (const [stop, label] of seen) {
            const y = u.valToPos(stop, "y", true);
            ctx.strokeStyle = ink;
            ctx.lineWidth = 1 * dpr;
            ctx.setLineDash([4 * dpr, 4 * dpr]);
            ctx.beginPath();
            ctx.moveTo(left, y);
            ctx.lineTo(left + width, y);
            ctx.stroke();
            ctx.setLineDash([]);
            const onRight = i % 2 === 0;
            drawLabel(ctx, `${label} ${pct(stop)}`, onRight ? left + width - 4 * dpr : left + 4 * dpr, y, onRight ? "right" : "left", ink, dpr, top);
            i += 1;
          }

          // Projection: dashed segment from the latest reading toward the reset, labelled at its visible end.
          list.forEach((s) => {
            const p = s.projection;
            if (!p?.from || !p?.to) return;
            const t0 = parseTime(p.from[0]) / 1000;
            const t1 = parseTime(p.to[0]) / 1000;
            const x0 = u.valToPos(t0, "x", true);
            const y0 = u.valToPos(p.from[1], "y", true);
            const x1 = u.valToPos(t1, "x", true);
            const y1 = u.valToPos(p.to[1], "y", true);
            const color = providerColor(s.provider);
            ctx.strokeStyle = color;
            ctx.lineWidth = 2 * dpr;
            ctx.setLineDash([6 * dpr, 4 * dpr]);
            ctx.beginPath();
            ctx.moveTo(x0, y0);
            ctx.lineTo(x1, y1);
            ctx.stroke();
            ctx.setLineDash([]);
            const xEnd = Math.min(x1, left + width - 2 * dpr);
            const frac = x1 === x0 ? 1 : (xEnd - x0) / (x1 - x0);
            const yEnd = y0 + (y1 - y0) * frac;
            const text = `${pct(p.to[1])} at reset`;
            drawLabel(ctx, text, xEnd, Math.max(top + 16 * dpr, yEnd - 4 * dpr), "right", cssVar("--ink"), dpr);
          });
          ctx.restore();
        },
      ],
    },
  };
}

function buildMain(node, list, range, settings, data) {
  const span = RANGE_SECONDS[range] ?? RANGE_SECONDS["7d"];
  const now = (parseTime(data.now) ?? nowMs()) / 1000;
  const hasProjection = list.some((s) => s.projection);
  const xMin = now - span;
  const xMax = hasProjection ? now + span * 0.25 : now;
  const aligned = alignSeries(list);
  const series = [
    {},
    ...list.map((s) => {
      const color = providerColor(s.provider);
      const long = isLongWindow(s.window);
      return {
        label: windowLabel(s.window),
        // Over a week or more the five-hour sawtooth recedes so the weekly trend reads first.
        stroke: long ? color : alpha(color, span > 86400 ? 0.35 : 0.6),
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
      x: { time: true, range: () => [xMin, xMax] },
      y: { range: [0, 100] },
    },
    axes: [
      { ...ax, space: 60 },
      { ...ax, size: 44, values: (_u, vals) => vals.map((v) => `${v}%`), splits: () => [0, 25, 50, 75, 100] },
    ],
    legend: { show: true, live: true },
    cursor: { drag: { x: false, y: false }, points: { size: 8 } },
    plugins: [overlayPlugin(list, settings)],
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
  const keys = [];
  const reps = [];
  for (const s of all) {
    const k = seriesKey(s);
    if (!keys.includes(k)) {
      keys.push(k);
      reps.push(s);
    }
  }
  if (!keys.includes(current.key)) current.key = keys[0] ?? null;
  box.replaceChildren(
    ...reps.map((s) => {
      const k = seriesKey(s);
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
        swatch(s.provider),
        selectorLabel(s, all),
      );
    }),
  );
}

function caption(list) {
  const parts = [];
  for (const s of list) {
    const last = s.points.at(-1);
    if (last) parts.push(`${windowLabel(s.window)} ${pct(last[1])} now`);
    if (s.current_reset) parts.push(`${windowLabel(s.window)} resets ${localDateTime(s.current_reset)}`);
    if (s.projection) {
      const hrs = Number(s.projection.basis_hours);
      parts.push(
        `Projection (display only): at the pace of the last ${Number.isFinite(hrs) ? duration(hrs * 3600000) : "readings"}, ` +
          `${windowLabel(s.window)} reaches ${pct(s.projection.to[1])} at its reset`,
      );
    }
  }
  if (!list.length) return "";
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
  if (!data || !window.uPlot) {
    chartNode.append(el("div", { class: "chart-empty", text: data ? "Chart library failed to load." : "Loading…" }));
    return;
  }
  const all = data.series ?? [];
  renderSelectors(all);
  for (const b of document.querySelectorAll("#history-ranges [data-range]")) {
    b.setAttribute("aria-checked", String(b.dataset.range === current.range));
  }
  const list = all.filter((s) => seriesKey(s) === current.key && (s.points ?? []).length);
  if (!list.length) {
    chartNode.append(el("div", { class: "chart-empty", text: "No readings in this range yet." }));
    cap.textContent = "";
  } else {
    // Weekly lines first so the five-hour line draws on top.
    list.sort((a, b) => Number(isLongWindow(b.window)) - Number(isLongWindow(a.window)));
    const name = list[0] ? `${providerName(list[0].provider)}${list[0].group && list[0].group !== list[0].provider ? ` ${list[0].group}` : ""}` : "";
    chartNode.setAttribute("aria-label", `${name} usage over the last ${current.range}`);
    main = buildMain(chartNode, list, current.range, current.settings, data);
    cap.textContent = caption(list);
  }

  const cr = (data.credits ?? []).find((c) => c.provider === "codex" && (c.points ?? []).length);
  creditsFig.hidden = !cr;
  if (cr) {
    credits = buildCredits(creditsNode, cr.points, current.range, data);
    const first = cr.points[0][1];
    const last = cr.points.at(-1)[1];
    document.getElementById("credits-caption").textContent =
      `Balance ${number(last, 2)} now; ${number(first - last, 2)} spent over the last ${current.range}.`;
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
    b.addEventListener("click", () => {
      current.range = b.dataset.range;
      onRange(current.range);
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

export function renderHistory(data, settings) {
  current.data = data;
  current.settings = settings;
  draw();
}

export function historyRange() {
  return current.range;
}
