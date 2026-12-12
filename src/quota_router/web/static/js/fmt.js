// Formatting, the server clock and a tiny DOM builder. No inline styles: classes and CSSOM only.

import { PageTokenError } from "./api.js";

let clockOffsetMs = 0;
let snapshotTime = null;

// Countdowns use the server's clock (demo fixtures carry a fixed "now").
export function syncClock(serverNowIso) {
  const t = Date.parse(serverNowIso);
  // Status and History are independent reads and can complete in either order.
  if (Number.isFinite(t) && (snapshotTime === null || t >= snapshotTime)) {
    snapshotTime = t;
    clockOffsetMs = t - Date.now();
  }
}

export function snapshotMs() {
  return snapshotTime ?? Date.now();
}

export function nowMs() {
  return Date.now() + clockOffsetMs;
}

export function parseTime(iso) {
  if (!iso) return null;
  const t = Date.parse(iso);
  return Number.isFinite(t) ? t : null;
}

const PROVIDERS = {
  claude: { name: "Claude", code: "CL" },
  codex: { name: "Codex", code: "CX" },
  gemini: { name: "AGY", code: "AG" },
};

// Antigravity's (`gemini`) model pools by their dashboard names. Display only: provider ids, group keys, the JSON
// API, the CLI and stored data keep the vendor's names.
const GROUPS = {
  gemini: {
    "Gemini Models": { name: "AGY-Gemini", color: "gemini" },
    "Claude and GPT models": { name: "AGY-Claude", color: "agy-claude" },
  },
};

function knownGroup(provider, group) {
  const pools = Object.hasOwn(GROUPS, provider) ? GROUPS[provider] : null;
  return pools && Object.hasOwn(pools, group) ? pools[group] : null;
}

export function providerName(p) {
  return Object.hasOwn(PROVIDERS, p) ? PROVIDERS[p].name : p;
}

export function providerCode(p) {
  return Object.hasOwn(PROVIDERS, p) ? PROVIDERS[p].code : String(p).slice(0, 2).toUpperCase();
}

// A pool's display name: "AGY-Gemini" for Antigravity's "Gemini Models", else the vendor's group name.
export function groupName(provider, group) {
  return knownGroup(provider, group)?.name ?? group;
}

// The name of one provider's pool on its own: "AGY-Claude", "Claude", or "Provider · group" for unknown pools.
export function sourceName(provider, group) {
  const known = knownGroup(provider, group);
  if (known) return known.name;
  if (group && group !== provider) return `${providerName(provider)} · ${group}`;
  return providerName(provider);
}

// The color token a provider (and pool) draws in: Antigravity's two pools get two steps of its blue.
function colorKey(p, group) {
  const known = knownGroup(p, group);
  if (known) return known.color;
  return Object.hasOwn(PROVIDERS, p) ? p : "other";
}

export function providerClass(p, group = null) {
  return `p-${colorKey(p, group)}`;
}

export function providerColor(p, group = null) {
  const css = getComputedStyle(document.documentElement);
  const v = css.getPropertyValue(`--c-${colorKey(p, group)}`).trim();
  return v || "#6250d6";
}

export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

const WINDOW_LABELS = { five_hour: "5H", seven_day: "7D", weekly: "7D" };

export function windowLabel(w) {
  return Object.hasOwn(WINDOW_LABELS, w) ? WINDOW_LABELS[w] : w;
}

// In prose, translate window references while preserving model ids, user notes and configuration keys.
export function reasonLabel(reason) {
  // A custom configured key can contain spaces, punctuation, or words that themselves look like a reason.
  return reason.split(/(configured window .*? is not in the reading)/s).map(reasonPartLabel).join("");
}

function reasonPartLabel(part) {
  if (part.startsWith("configured window ")) {
    return part.replace(/^configured window (five_hour|weekly|seven_day)(?= (?:\(orchestrator floor\) )?is not in the reading$)/,
      (_, name) => `configured window ${windowLabel(name)}`);
  }
  return part
    .replace(/(windows\[\d+\] )(five_hour|weekly|seven_day)(?=\s|[,);]|$)/g,
      (_, prefix, name) => prefix + windowLabel(name))
    .replace(/(no fresh |missing its )([\w, ]+?)( window| bucket)\b/g,
      (_, prefix, names, suffix) => prefix + names.split(", ").map(windowLabel).join(", ") + suffix)
    .replace(/\b(five_hour|seven_day)(?= was at 100%)/g, windowLabel)
    .replace(/\bno weekly window\b/g, "no 7D window")
    .replace(/gemini reports no windows in group '(Gemini Models|Claude and GPT models)'/g,
      (_, group) => `${groupName("gemini", group)} reports no windows`);
}

export function settingLabel(key) {
  const match = /^providers\.(\w+)\.stop_at\.(.+)$/.exec(key);
  return match ? `${providerName(match[1])} ${windowLabel(match[2])} stop threshold` : key;
}

export function isLongWindow(w) {
  return w === "weekly" || w === "seven_day";
}

export function pct(v, digits = 0) {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return "–";
  const n = Number(v);
  const d = digits === 0 && n > 99 && n < 100 ? 1 : digits;
  return `${n.toFixed(d)}%`;
}

export function usd(v) {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return "–";
  const n = Number(v);
  return n >= 100 ? `$${n.toFixed(0)}` : `$${n.toFixed(2)}`;
}

export function tokens(v) {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return "–";
  const n = Number(v);
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `${Math.round(n / 1e3)}k`;
  return String(n);
}

export function number(v, digits = 2) {
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return "–";
  return Number(v).toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

// "2d 4h", "3h 05m", "12m", "now"
export function duration(ms) {
  if (!Number.isFinite(ms)) return "–";
  const neg = ms < 0;
  let s = Math.round(Math.abs(ms) / 1000);
  const d = Math.floor(s / 86400);
  s -= d * 86400;
  const h = Math.floor(s / 3600);
  s -= h * 3600;
  const m = Math.floor(s / 60);
  let out;
  if (d > 0) out = `${d}d ${h}h`;
  else if (h > 0) out = `${h}h ${String(m).padStart(2, "0")}m`;
  else if (m > 0) out = `${m}m`;
  else out = "<1m";
  return neg ? `${out} ago` : out;
}

export function countdown(iso) {
  const t = parseTime(iso);
  if (t === null) return "no reset time";
  const ms = t - nowMs();
  if (ms <= 0) return `passed ${duration(-ms)} ago`;
  return `in ${duration(ms)}`;
}

const dtFmt = new Intl.DateTimeFormat(undefined, {
  weekday: "short",
  hour: "numeric",
  minute: "2-digit",
});
const dateTimeFmt = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
});

export function localTime(iso) {
  const t = parseTime(iso);
  return t === null ? "–" : dtFmt.format(t);
}

export function localDateTime(iso) {
  const t = parseTime(iso);
  return t === null ? "–" : dateTimeFmt.format(t);
}

// <input type="datetime-local" step="1"> value <-> ISO UTC with Z. Seconds are kept both ways.
export function toLocalInput(iso) {
  const t = parseTime(iso);
  if (t === null) return "";
  const d = new Date(t);
  const pad = (n) => String(n).padStart(2, "0");
  const date = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  return `${date}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function fromLocalInput(value) {
  if (!value) return null;
  const t = new Date(value).getTime();
  if (!Number.isFinite(t)) return null;
  return new Date(t).toISOString().replace(/\.\d{3}Z$/, "Z");
}

// el("div", {class: "x", text: "hi", attrs: {...}, on: {click: fn}}, child, ...)
export function el(tag, opts = {}, ...children) {
  const node = document.createElement(tag);
  if (opts.class) node.className = opts.class;
  if (opts.text !== undefined && opts.text !== null) node.textContent = String(opts.text);
  if (opts.attrs) {
    for (const [k, v] of Object.entries(opts.attrs)) {
      if (v === false || v === null || v === undefined) continue;
      node.setAttribute(k, v === true ? "" : String(v));
    }
  }
  if (opts.on) for (const [k, fn] of Object.entries(opts.on)) node.addEventListener(k, fn);
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

export function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== null && v !== undefined) node.setAttribute(k, String(v));
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

export function badge(text, tone) {
  return el("span", { class: `badge${tone ? ` badge-${tone}` : ""}`, text });
}

export function swatch(provider, group = null) {
  return el("span", { class: `swatch ${providerClass(provider, group)}`, attrs: { "aria-hidden": "true" } });
}

const STATUS_TONE = { ok: "good", stale: "warn", unknown: "critical" };
export function statusBadge(status) {
  return badge(status ?? "unknown", STATUS_TONE[status] ?? "critical");
}

const DECISION_TONE = { run: "good", wait: "warn", hold: "serious", veto: "critical" };
export function decisionBadge(decision) {
  return badge(decision ?? "–", DECISION_TONE[decision]);
}

let toastTimer = null;
// The message of a warning toast while it is on screen. An error that follows it (a reload after the save that
// failed) is shown beside it, not in its place, so the warning isn't lost. Info and new warnings replace it.
let shownWarning = null;

// tone: false (info), true (error) or "warn" (the change happened, but something about it needs attention).
export function toast(message, tone = false) {
  const t = document.getElementById("toast");
  if (!t) return;
  const isError = tone === true;
  const isWarn = tone === "warn";
  if (isError && shownWarning !== null) {
    t.replaceChildren(el("div", { text: shownWarning }), el("div", { text: message }));
  } else {
    shownWarning = isWarn ? message : null;
    t.textContent = message;
  }
  t.classList.toggle("toast-error", isError);
  t.classList.toggle("toast-warn", isWarn);
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    t.hidden = true;
    shownWarning = null;
  }, isError || isWarn ? 7000 : 3500);
}

// A saved change's toast. The server answers 200 with `audit_error` when the change was saved but its audit row
// was not written: the change still reads as saved, with a warning.
export function toastSaved(message, response) {
  const problem = response && typeof response.audit_error === "string" ? response.audit_error : null;
  if (problem) toast(`${message} Warning: ${problem}.`, "warn");
  else toast(message);
}

export function reportError(error, section) {
  if (error instanceof PageTokenError) {
    for (const banner of document.querySelectorAll("[data-reload-banner]")) banner.hidden = false;
    const dialog = document.querySelector("dialog[open]");
    dialog?.querySelector("[data-reload-banner]")?.scrollIntoView({ block: "nearest" });
    return;
  }
  toast(section ? `${section}: ${error.message}` : error.message, true);
}
