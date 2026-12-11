// "Resets" card: a 7-day timeline (one lane per provider), the upcoming list, and the free-reset forms.

import { api } from "./api.js";
import {
  countdown,
  el,
  fromLocalInput,
  localTime,
  nowMs,
  parseTime,
  pct,
  providerClass,
  providerCode,
  providerName,
  svg,
  swatch,
  toast,
  toastSaved,
  windowLabel,
} from "./fmt.js";

const DAY = 86400000;
const SPAN = 7 * DAY;
let last = null;

function lanes(data) {
  const order = ["claude", "codex", "gemini"];
  const seen = new Set();
  for (const w of data.windows ?? []) seen.add(w.provider);
  for (const f of data.free_resets ?? []) seen.add(f.provider);
  return [...seen].sort((a, b) => {
    const ia = order.indexOf(a);
    const ib = order.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || String(a).localeCompare(String(b));
  });
}

function windowName(w) {
  const pool = w.group && w.group !== w.provider ? ` · ${w.group}` : "";
  return `${providerName(w.provider)}${pool} ${windowLabel(w.window)}`;
}

function renderTimeline(data) {
  const box = document.getElementById("resets-timeline");
  const width = Math.max(280, Math.floor(box.clientWidth || 320));
  const provs = lanes(data);
  const laneH = 34;
  const labelW = 34;
  const top = 6;
  const axisH = 22;
  const height = top + provs.length * laneH + axisH;
  const now = nowMs();
  const x0 = labelW + 8;
  const x1 = width - 10;
  const xOf = (t) => x0 + ((t - now) / SPAN) * (x1 - x0);

  const root = svg("svg", {
    viewBox: `0 0 ${width} ${height}`,
    width,
    height,
    role: "img",
    "aria-label": "Window resets and free-reset expiries over the next 7 days; the list below has the details",
  });

  // Day gridlines at local midnights.
  const start = new Date(now);
  start.setHours(24, 0, 0, 0);
  const dayFmt = new Intl.DateTimeFormat(undefined, { weekday: "short" });
  for (let t = start.getTime(); t < now + SPAN; t += DAY) {
    const x = xOf(t);
    root.append(svg("line", { class: "tl-gridline", x1: x, x2: x, y1: top, y2: top + provs.length * laneH }));
    if (x < x1 - 14) {
      root.append(svg("text", { class: "tl-day", x: x + 3, y: height - 6 }, dayFmt.format(t)));
    }
  }
  const axisY = top + provs.length * laneH;
  root.append(svg("line", { class: "tl-axis", x1: x0, x2: x1, y1: axisY, y2: axisY }));
  root.append(svg("line", { class: "tl-now", x1: x0, x2: x0, y1: top, y2: axisY }));
  root.append(svg("text", { class: "tl-day", x: x0 - 2, y: height - 6, "text-anchor": "end" }, "now"));

  provs.forEach((p, i) => {
    const cy = top + i * laneH + laneH / 2;
    root.append(
      svg("text", { class: "tl-lane-label", x: 0, y: cy + 4 }, svg("title", {}, providerName(p)), providerCode(p)),
    );
    const g = svg("g", { class: providerClass(p) });
    for (const w of data.windows ?? []) {
      if (w.provider !== p) continue;
      const t = parseTime(w.resets_at);
      if (t === null || t < now || t > now + SPAN) continue;
      g.append(
        svg(
          "circle",
          { class: "tl-mark", cx: xOf(t), cy, r: 7 },
          svg("title", {}, `${windowName(w)} resets ${localTime(w.resets_at)} (${countdown(w.resets_at)})`),
        ),
      );
    }
    for (const f of data.free_resets ?? []) {
      if (f.provider !== p) continue;
      const t = parseTime(f.expires_at);
      if (t === null || t < now || t > now + SPAN) continue;
      const x = xOf(t);
      const r = 8;
      g.append(
        svg(
          "polygon",
          { class: "tl-mark-free", points: `${x},${cy - r} ${x + r},${cy} ${x},${cy + r} ${x - r},${cy}` },
          svg("title", {}, `${providerName(p)} free reset expires ${localTime(f.expires_at)} (${countdown(f.expires_at)})`),
        ),
      );
    }
    root.append(g);
  });
  box.replaceChildren(root);
}

function resetItem(provider, what, iso, extra) {
  return el(
    "li",
    { class: "reset-item" },
    swatch(provider),
    el("div", {}, el("div", { class: "reset-what", text: what }), el("div", { class: "reset-when", text: extra })),
    el("span", { class: "reset-in num", attrs: { "data-reset": iso ?? "" }, text: countdown(iso) }),
  );
}

export function renderResets(data) {
  last = data;
  renderTimeline(data);
  const list = document.getElementById("resets-list");
  const windows = (data.windows ?? []).filter((w) => w.resets_at);
  list.replaceChildren(
    ...windows.map((w) =>
      resetItem(w.provider, `${windowName(w)} · ${pct(w.used_percent)} used`, w.resets_at, localTime(w.resets_at)),
    ),
  );
  if (!windows.length) list.append(el("li", { class: "empty", text: "No reset times reported." }));

  const free = document.getElementById("free-resets-list");
  const fr = data.free_resets ?? [];
  free.replaceChildren(
    ...fr.map((f) =>
      resetItem(
        f.provider,
        `${providerName(f.provider)} free reset${f.note ? ` · ${f.note}` : ""}`,
        f.expires_at,
        `expires ${localTime(f.expires_at)}`,
      ),
    ),
  );
  if (!fr.length) free.append(el("li", { class: "empty", text: "No free resets in the inventory." }));
}

export function initResets(reload) {
  const addForm = document.getElementById("free-add-form");
  addForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const fd = new FormData(addForm);
    const expires = fromLocalInput(fd.get("expires_at"));
    if (!expires) {
      toast("Enter a valid expiry time.", true);
      return;
    }
    if (parseTime(expires) <= nowMs()) {
      toast("The expiry must be in the future.", true);
      return;
    }
    const body = { provider: fd.get("provider"), expires_at: expires };
    const note = String(fd.get("note") ?? "").trim();
    if (note) body.note = note;
    const btn = addForm.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      const saved = await api.addFreeReset(body);
      toastSaved(`Added a ${providerName(body.provider)} free reset.`, saved);
      addForm.reset();
      await reload();
    } catch (e) {
      toast(e.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  const useForm = document.getElementById("free-use-form");
  useForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const provider = new FormData(useForm).get("provider");
    if (!window.confirm(`Remove ${providerName(provider)}'s soonest-expiring free reset?`)) return;
    const btn = useForm.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      const used = await api.useFreeReset(provider);
      toastSaved(`Used a ${providerName(provider)} free reset.`, used);
      await reload();
    } catch (e) {
      toast(e.message, true);
    } finally {
      btn.disabled = false;
    }
  });

  let pending = 0;
  new ResizeObserver(() => {
    cancelAnimationFrame(pending);
    pending = requestAnimationFrame(() => last && renderTimeline(last));
  }).observe(document.getElementById("resets-timeline"));
}
