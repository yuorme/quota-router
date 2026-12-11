// "Cost ledger" card: per-PR rollup, expandable to its entries, with an add/edit dialog and soft delete.

import { api } from "./api.js";
import { LEDGER_FIELDS, ledgerCreate, ledgerPatch, timesInOrder } from "./forms.js";
import {
  badge,
  duration,
  el,
  localDateTime,
  parseTime,
  pct,
  providerName,
  swatch,
  toLocalInput,
  toast,
  tokens,
  usd,
  windowLabel,
} from "./fmt.js";

const TIMES = new Set(["started_at", "ended_at"]);

let reload = async () => {};
const expanded = new Set();
let editing = null;
let initial = {}; // control values as populated, compared on save

function prKey(repo, pr) {
  return `${repo}#${pr}`;
}

function verdictBadge(v) {
  if (v === "approve") return badge("approve", "good");
  if (v === "request_changes") return badge("changes requested", "serious");
  return null;
}

function deltaText(qd) {
  if (!Array.isArray(qd) || !qd.length) return null;
  return qd
    .map((d) => {
      const pool = d.group && d.group !== d.provider ? ` · ${d.group}` : "";
      return `${providerName(d.provider)}${pool} ${windowLabel(d.window)} ${pct(d.before)} → ${pct(d.after)}`;
    })
    .join("; ");
}

function entryItem(e) {
  const title = [e.kind, e.round !== null && e.round !== undefined ? `r${e.round}` : null].filter(Boolean).join(" ");
  const who = `${e.model}${e.effort ? ` ${e.effort}` : ""}`;
  const head = el(
    "div",
    { class: "entry-head" },
    swatch(e.provider),
    el("span", { class: "entry-title", text: title }),
    el("span", { text: who }),
  );
  const vb = verdictBadge(e.verdict);
  if (vb) head.append(vb);
  if (e.blockers) head.append(badge(`${e.blockers} blocker${e.blockers === 1 ? "" : "s"}`, "critical"));
  if (!e.ended_at && e.started_at) head.append(badge("running", "warn"));

  const facts = el("p", { class: "entry-facts" });
  facts.append(el("span", { class: "num", text: `${tokens(e.tokens)} tokens` }));
  facts.append(el("span", { class: "num", text: usd(e.usd_estimate) }));
  const t0 = parseTime(e.started_at);
  const t1 = parseTime(e.ended_at);
  if (t0 !== null && t1 !== null) facts.append(el("span", { text: duration(t1 - t0) }));
  if (e.started_at) facts.append(el("span", { text: localDateTime(e.started_at) }));
  if (e.issue) facts.append(el("span", { text: `issue #${e.issue}` }));

  const li = el("li", { class: "entry" }, head, facts);
  if (e.note) li.append(el("p", { class: "entry-note", text: e.note }));
  const dt = deltaText(e.quota_delta);
  if (dt) li.append(el("p", { class: "delta", text: `Quota: ${dt}` }));
  li.append(
    el(
      "div",
      { class: "entry-actions" },
      el("button", {
        class: "btn btn-small",
        text: "Edit",
        attrs: { type: "button", "aria-label": `Edit entry ${e.id}` },
        on: { click: () => openDialog(e) },
      }),
      el("button", {
        class: "btn btn-small",
        text: "Delete",
        attrs: { type: "button", "aria-label": `Delete entry ${e.id}` },
        on: { click: () => removeEntry(e) },
      }),
    ),
  );
  return li;
}

function cell(label, text, cls = "num") {
  return el("td", { class: cls, attrs: { "data-label": label }, text });
}

function rollupRows(r, entries) {
  const key = prKey(r.repo, r.pr);
  const open = expanded.has(key);
  const mine = entries.filter((e) => e.repo === r.repo && e.pr === r.pr);
  const toggle = el("button", {
    class: "btn-link",
    text: `${open ? "Hide" : "Show"} ${mine.length} ${mine.length === 1 ? "entry" : "entries"}`,
    attrs: { type: "button", "aria-expanded": String(open) },
    on: {
      click: () => {
        if (expanded.has(key)) expanded.delete(key);
        else expanded.add(key);
        render(lastRollup, lastEntries);
      },
    },
  });
  const prCell = el(
    "td",
    { class: "pr-cell" },
    el("div", {}, el("strong", { text: `${r.repo} #${r.pr}` })),
    el("div", { class: "pr-models", text: (r.models ?? []).join(", ") }),
    toggle,
  );
  const row = el(
    "tr",
    { class: "pr-row" },
    prCell,
    cell("Rounds", r.rounds ?? "–"),
    cell("Jobs", r.jobs ?? "–"),
    cell("Tokens", tokens(r.tokens)),
    cell("Coder", usd(r.coder_usd)),
    cell("Review", usd(r.review_usd)),
    cell("Blockers", r.blockers ?? "–"),
    cell("$/blocker", usd(r.usd_per_blocker)),
  );
  const rows = [row];
  if (open) {
    rows.push(
      el(
        "tr",
        { class: "expand-row" },
        el("td", { attrs: { colspan: "8" } }, el("ul", { class: "entries" }, mine.map(entryItem))),
      ),
    );
  }
  return rows;
}

let lastRollup = { prs: [] };
let lastEntries = [];

function render(rollup, entries) {
  lastRollup = rollup;
  lastEntries = entries;
  const box = document.getElementById("ledger-rollup");
  const prs = rollup.prs ?? [];
  const head = el(
    "thead",
    {},
    el(
      "tr",
      {},
      el("th", { text: "PR", attrs: { scope: "col" } }),
      ...["Rounds", "Jobs", "Tokens", "Coder", "Review", "Blockers", "$/blocker"].map((h) =>
        el("th", { class: "num", text: h, attrs: { scope: "col" } }),
      ),
    ),
  );
  const body = el("tbody", {}, prs.flatMap((r) => rollupRows(r, entries)));
  const table = el("table", { class: "ltable" }, el("caption", { class: "visually-hidden", text: "Cost per pull request" }), head, body);
  box.replaceChildren(table);
  if (!prs.length) box.append(el("p", { class: "empty", text: "No ledger entries yet." }));

  const loose = entries.filter((e) => e.pr === null || e.pr === undefined);
  if (loose.length) {
    box.append(
      el(
        "details",
        { class: "form-details" },
        el("summary", { text: `Not tied to a PR (${loose.length})` }),
        el("ul", { class: "entries" }, loose.map(entryItem)),
      ),
    );
  }
}

async function removeEntry(e) {
  if (!window.confirm(`Delete ledger entry ${e.id} (${e.kind} ${e.model})?`)) return;
  try {
    await api.deleteLedger(e.id);
    toast(`Entry ${e.id} deleted.`);
    await reload();
  } catch (err) {
    toast(err.message, true);
  }
}

function readControls(form) {
  const out = {};
  for (const f of LEDGER_FIELDS) {
    const input = form.elements.namedItem(f);
    if (input) out[f] = String(input.value ?? "");
  }
  return out;
}

function openDialog(entry) {
  editing = entry ?? null;
  const dialog = document.getElementById("ledger-dialog");
  const form = document.getElementById("ledger-form");
  form.reset();
  document.getElementById("ledger-dialog-title").textContent = entry ? `Edit entry ${entry.id}` : "Add ledger entry";
  for (const f of LEDGER_FIELDS) {
    const input = form.elements.namedItem(f);
    if (!input) continue;
    const v = entry ? entry[f] : undefined;
    if (TIMES.has(f)) input.value = v ? toLocalInput(v) : "";
    else input.value = v === null || v === undefined ? "" : String(v);
  }
  if (!entry) {
    form.elements.namedItem("kind").value = "code";
    form.elements.namedItem("provider").value = "claude";
  }
  // Read back what the controls actually hold, so an untouched field compares equal.
  initial = readControls(form);
  dialog.showModal();
}

export function initLedger(reloadFn) {
  reload = reloadFn;
  const dialog = document.getElementById("ledger-dialog");
  const form = document.getElementById("ledger-form");
  document.getElementById("ledger-add-btn").addEventListener("click", () => openDialog(null));
  document.getElementById("ledger-cancel").addEventListener("click", () => dialog.close());
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const current = readControls(form);
    const result = editing ? ledgerPatch(initial, current) : ledgerCreate(current);
    if (result.errors.length) {
      toast(`Not saved: ${result.errors.join("; ")}.`, true);
      return;
    }
    const values = editing ? result.patch : result.body;
    const started = "started_at" in values ? values.started_at : editing?.started_at;
    const ended = "ended_at" in values ? values.ended_at : editing?.ended_at;
    if (!timesInOrder(started, ended)) {
      toast("Ended must not be before started.", true);
      return;
    }
    const btn = form.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      if (editing) {
        if (!Object.keys(values).length) {
          dialog.close();
          return;
        }
        await api.patchLedger(editing.id, values);
        toast(`Entry ${editing.id} updated.`);
      } else {
        await api.addLedger(values);
        toast("Entry added.");
      }
      dialog.close();
      await reload();
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
    }
  });
}

export function renderLedger(rollup, ledger) {
  render(rollup ?? { prs: [] }, ledger?.entries ?? []);
}
