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
  nearestLine,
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
  sourceName,
  swatch,
  windowLabel,
  windowShort,
} from "./fmt.js";
import { stopAt } from "./now.js";

const MAX_RESET_LINES = 10; // more past resets than this (five-hour windows over a week) is noise
const LABEL_ROWS = 4;

let main = null;
let credits = null;
let observer = null;
let current = { data: null, range: "7d", key: ALL, settings: null };

function seriesColor(s) {
  return providerColor(s.provider, s.group);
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

function resetLabel(r) {
  return `${sourceName(r.provider, r.group)} ${windowShort(r.window)}`;
}

function resetText(r) {
  return `${sourceName(r.provider, r.group)} ${windowLabel(r.window).toLowerCase()} resets ${localDateTime(r.iso)} (${countdown(r.iso)})`;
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
          const i = x === undefined || x < 0 ? -1 : nearestLine(upcoming.map((r) => u.valToPos(r.t, "x")), x);
          if (i < 0) {
            tip.hidden = true;
            return;
          }
          const lx = u.valToPos(upcoming[i].t, "x");
          tip.textContent = resetText(upcoming[i]);
          tip.classList.toggle("chart-tip-left", lx > u.over.clientWidth / 2);
          tip.style.left = `${lx}px`;
          tip.hidden = false;
        },
      ],
    },
  };
}

function overlayPlugin(list, settings, domain, upcoming) {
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
          for (const r of upcoming) {
            const color = providerColor(r.provider, r.group);
            const x = u.valToPos(r.t, "x", true);
            ctx.strokeStyle = color;
            ctx.lineWidth = (isLongWindow(r.window) ? 2 : 1.5) * dpr;
            ctx.setLineDash([5 * dpr, 4 * dpr]);
            ctx.beginPath();
            ctx.moveTo(x, top);
            ctx.lineTo(x, top + height);
            ctx.stroke();
            const w = ctx.measureText(resetLabel(r)).width + 13 * dpr;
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
            ctx.fillStyle = providerColor(r.provider, r.group);
            ctx.fillRect(flipped ? b.right - 9 * dpr : b.left + 3 * dpr, y + 3 * dpr, 6 * dpr, h - 6 * dpr);
            ctx.fillStyle = cssVar("--ink-2");
            ctx.textAlign = "left";
            ctx.textBaseline = "middle";
            ctx.fillText(resetLabel(r), flipped ? b.left + 3 * dpr : b.left + 12 * dpr, y + h / 2);
          });

          // stop_at guides: dashed horizontal lines in muted ink; nearby stops share a label.
          const ink = cssVar("--ink-2");
          const guides = stopLabels(
            list.map((s) => ({ stop: stopAt(settings, s.provider, s.window), window: windowShort(s.window) })),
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
            drawLabel(ctx, g.text, onRight ? left + width - 4 * dpr : left + 4 * dpr, y, onRight ? "right" : "left", ink, dpr, top);
          });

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
            const color = seriesColor(s);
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

function tickLabel(t, domain, step) {
  if (t === domain.now) return "now";
  const d = new Date(t * 1000);
  if (d.getHours() === 0 && d.getMinutes() === 0) return dayFmt.format(d);
  return step >= 86400 ? dayFmt.format(d) : hourFmt.format(d);
}

const dayFmt = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric" });
const hourFmt = new Intl.DateTimeFormat(undefined, { hour: "numeric" });

function buildMain(node, list, range, settings, data) {
  const now = (parseTime(data.now) ?? nowMs()) / 1000;
  const domain = timeDomain(range, now);
  const span = RANGE_SECONDS[range] ?? RANGE_SECONDS["7d"];
  const upcoming = upcomingResets(list, domain);
  const aligned = alignSeries(list);
  const many = list.length > 2;
  const series = [
    {
      label: "Time",
      value: (_u, v) => (v === null || v === undefined ? "–" : localDateTime(new Date(v * 1000).toISOString())),
    },
    ...list.map((s) => {
      const color = seriesColor(s);
      const long = isLongWindow(s.window);
      return {
        label: many ? seriesName(s) : windowLabel(s.window),
        // Over a week or more the five-hour sawtooth recedes so the weekly trend reads first.
        stroke: long ? color : alpha(color, span > 86400 ? 0.45 : 0.7),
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
    plugins: [overlayPlugin(list, settings, domain, upcoming), tooltipPlugin(upcoming)],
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
}

function caption(list, upcoming) {
  if (!list.length) return "";
  const parts = [];
  for (const s of list) {
    const last = s.points.at(-1);
    let text = `${seriesName(s)} ${last ? pct(last[1]) : "–"} now`;
    if (s.current_reset) text += `, resets ${localDateTime(s.current_reset)}`;
    parts.push(text);
    if (s.projection) {
      const hrs = Number(s.projection.basis_hours);
      parts.push(
        `Projection (display only): at the pace of the last ${Number.isFinite(hrs) ? duration(hrs * 3600000) : "readings"}, ` +
          `${seriesName(s)} reaches ${pct(s.projection.to[1])} at its reset`,
      );
    }
  }
  parts.push(
    upcoming.length
      ? "Dashed vertical lines mark the resets in the next 7 days; the solid line marks now"
      : "No reported resets in the next 7 days; the solid line marks now",
  );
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
  const list = selectSeries(all, current.key);
  if (!list.length) {
    chartNode.append(el("div", { class: "chart-empty", text: "No readings in this range yet." }));
    cap.textContent = "";
  } else {
    const name = current.key === ALL ? "All quotas" : sourceName(list[0].provider, list[0].group);
    chartNode.setAttribute("aria-label", `${name}: usage over the last ${current.range} and resets over the next 7 days`);
    main = buildMain(chartNode, list, current.range, current.settings, data);
    const now = (parseTime(data.now) ?? nowMs()) / 1000;
    cap.textContent = caption(list, upcomingResets(list, timeDomain(current.range, now)));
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
