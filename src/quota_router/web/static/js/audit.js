// Pure audit formatting (no DOM): one readable line per audit row; the raw JSON stays for an expander.

import { localDateTime, providerName, settingLabel } from "./fmt.js";

const SKIP_DIFF = new Set(["updated_at", "created_at", "quota_delta", "deleted"]);
const MAX_DIFF = 3;

// old_json/new_json arrive as JSON text (or null); older rows or fixtures may carry plain values.
export function decode(v) {
  if (v === null || v === undefined) return null;
  if (typeof v !== "string") return v;
  try {
    return JSON.parse(v);
  } catch {
    return v;
  }
}

function scalar(v) {
  if (v && typeof v === "object" && !Array.isArray(v) && "schedule" in v && v.schedule) {
    const sc = v.schedule;
    return sc.effective !== null && sc.effective !== undefined ? `${sc.effective}% (${sc.label})` : sc.label;
  }
  if (v && typeof v === "object" && !Array.isArray(v) && "value" in v) v = v.value; // settings rows
  if (v === null || v === undefined) return "unset";
  if (typeof v === "object") return "…";
  const text = String(v);
  return text.length > 40 ? `${text.slice(0, 39)}…` : text;
}

function idOf(target, entry) {
  const m = /\/(\w[\w-]*)$/.exec(target ?? "");
  if (m) return `#${m[1]}`;
  return entry?.id !== undefined ? `#${entry.id}` : "";
}

function jobLabel(e) {
  if (!e || typeof e !== "object") return "";
  const kind = [e.kind, e.round !== null && e.round !== undefined ? `r${e.round}` : null].filter(Boolean).join(" ");
  const parts = [kind, e.model].filter(Boolean);
  return parts.length ? ` (${parts.join(", ")})` : "";
}

function diff(before, after) {
  if (!before || !after || typeof before !== "object" || typeof after !== "object") return "";
  const keys = [...new Set([...Object.keys(before), ...Object.keys(after)])].filter(
    (k) => !SKIP_DIFF.has(k) && JSON.stringify(before[k] ?? null) !== JSON.stringify(after[k] ?? null),
  );
  if (!keys.length) return "";
  const shown = keys.slice(0, MAX_DIFF).map((k) => `${k} ${scalar(before[k])} → ${scalar(after[k])}`);
  if (keys.length > MAX_DIFF) shown.push(`+${keys.length - MAX_DIFF} more`);
  return `: ${shown.join(", ")}`;
}

function freeReset(fr, fmtTime) {
  if (!fr || typeof fr !== "object") return "";
  const parts = [providerName(fr.provider)];
  if (fr.expires_at) parts.push(`expires ${fmtTime(fr.expires_at)}`);
  if (fr.note) parts.push(`“${fr.note}”`);
  return parts.join(", ");
}

// "settings · providers.claude.allow_credits: false → true", "ledger add #2 (review r1, sol)", ...
export function auditWhat(entry, fmtTime = localDateTime) {
  const before = decode(entry.old_json ?? entry.old);
  const after = decode(entry.new_json ?? entry.new);
  const target = entry.target ?? "";
  switch (entry.action) {
    case "settings.set":
      return `settings · ${settingLabel(target)}: ${scalar(before)} → ${scalar(after)}`;
    case "settings.clear":
      return `settings · ${settingLabel(target)}: ${scalar(before)} → ${scalar(after)} (override removed)`;
    case "free_resets.add":
      return `free reset added · ${freeReset(after, fmtTime) || target}`;
    case "free_resets.use":
      return `free reset used · ${freeReset(before, fmtTime) || target}`;
    case "ledger.add":
      return `ledger add ${idOf(target, after)}${jobLabel(after)}`;
    case "ledger.edit":
      return `ledger edit ${idOf(target, after)}${jobLabel(after ?? before)}${diff(before, after)}`;
    case "ledger.delete":
      return `ledger delete ${idOf(target, before)}${jobLabel(before)}`;
    default:
      return [entry.action, target].filter(Boolean).join(" · ");
  }
}

export function auditLine(entry, fmtTime = localDateTime) {
  return [fmtTime(entry.at), entry.actor, auditWhat(entry, fmtTime)].filter(Boolean).join(" · ");
}

export function auditJson(entry) {
  const pretty = (v) => (v === null ? "null" : JSON.stringify(v, null, 2));
  return `old: ${pretty(decode(entry.old_json ?? entry.old))}\nnew: ${pretty(decode(entry.new_json ?? entry.new))}`;
}
