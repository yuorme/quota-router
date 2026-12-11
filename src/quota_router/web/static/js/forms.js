// Pure ledger-form logic (no DOM), so it can be tested on its own.
// Controls are compared as the raw strings they were populated with: a field the user didn't touch is never
// sent, so an edit can't round a stored time or price it didn't mean to change.

import { fromLocalInput } from "./fmt.js";

export const LEDGER_FIELDS = [
  "repo", "pr", "issue", "kind", "round", "provider", "model", "effort",
  "tokens", "usd_estimate", "verdict", "blockers", "started_at", "ended_at", "note",
];
const COUNTS = { pr: 1, issue: 1, round: 0, tokens: 0, blockers: 0 }; // field -> minimum
const TIMES = new Set(["started_at", "ended_at"]);

// Whole numbers via Number + isSafeInteger: "1e3" is 1000, "1.5" and "12abc" are errors (never truncated).
export function parseCount(raw, min = 0) {
  const text = String(raw ?? "").trim();
  if (text === "") return { value: null };
  const n = Number(text);
  if (!Number.isSafeInteger(n)) return { error: "must be a whole number" };
  if (n < min) return { error: `must be ${min} or more` };
  return { value: n };
}

// Any finite, non-negative amount the server accepts (no step rounding).
export function parseMoney(raw) {
  const text = String(raw ?? "").trim();
  if (text === "") return { value: null };
  const n = Number(text);
  if (!Number.isFinite(n)) return { error: "must be a number" };
  if (n < 0) return { error: "must be 0 or more" };
  return { value: n };
}

export function parseField(field, raw) {
  if (field in COUNTS) return parseCount(raw, COUNTS[field]);
  if (field === "usd_estimate") return parseMoney(raw);
  const text = String(raw ?? "").trim();
  if (text === "") return { value: null };
  if (TIMES.has(field)) {
    const iso = fromLocalInput(text);
    return iso ? { value: iso } : { error: "must be a valid date and time" };
  }
  return { value: text };
}

function collect(fields, current) {
  const out = {};
  const errors = [];
  for (const f of fields) {
    const r = parseField(f, current[f]);
    if (r.error) errors.push(`${f} ${r.error}`);
    else out[f] = r.value;
  }
  return { values: out, errors };
}

// Edit: only fields whose control value differs from what the dialog was opened with.
export function ledgerPatch(initial, current) {
  const changed = LEDGER_FIELDS.filter((f) => String(current[f] ?? "") !== String(initial[f] ?? ""));
  const { values, errors } = collect(changed, current);
  return { patch: values, errors };
}

// Add: every non-empty field (an empty USD estimate lets the server price the entry).
export function ledgerCreate(current) {
  const { values, errors } = collect(LEDGER_FIELDS, current);
  const body = Object.fromEntries(Object.entries(values).filter(([, v]) => v !== null));
  return { body, errors };
}

// Final check on the times the entry would end up with (patched values over the stored ones).
export function timesInOrder(started, ended) {
  if (!started || !ended) return true;
  return Date.parse(ended) >= Date.parse(started);
}
