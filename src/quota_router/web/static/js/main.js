// Entry point: loads every section, wires the Refresh button, and keeps countdowns current.

import { api } from "./api.js";
import { localDateTime, localTime, reportError, syncClock, toast } from "./fmt.js";
import { initHistory, renderHistory } from "./history.js";
import { initLedger, renderLedger } from "./ledger.js";
import { renderNow, tickCountdowns } from "./now.js";
import { initResets, renderResets } from "./resets.js";
import { makeCommit, renderAudit, renderSettings } from "./settings.js";

// `updating`: plan inputs changed (a setting, a free reset, a refresh) and a fresh status hasn't arrived yet.
const state = { status: null, settings: null, history: null, range: "7d", updating: false };
// Each status load takes a number; only the latest one applies, so an older poll can't overwrite newer plans.
let statusSeq = 0;
let historySeq = 0;
// Status reads triggered by edits must also wait for another tab's refresh.
let refreshPhase = null;

function drawNow() {
  if (state.status) renderNow(state.status, state.settings, state.updating);
}

function setUpdated() {
  const node = document.getElementById("updated");
  const s = state.status;
  node.textContent = s?.now ? `As of ${localTime(s.now)}` : "No reading yet";
  node.title = s?.now ? localDateTime(s.now) : "";
}

// `settles`: this status may clear "updating" (false for a read that started while a refresh was collecting).
function applyStatus(status, settles = true) {
  state.status = status;
  if (settles) state.updating = false;
  syncClock(status.now);
  if (state.history) renderHistory(state.history, state.settings, status);
  setUpdated();
  drawNow();
}

async function loadStatus() {
  const mine = ++statusSeq;
  // A read that starts before a refresh's POST completes can't show what that refresh records.
  const settles = refreshPhase !== "collecting";
  try {
    const status = await api.status(refreshPhase === "waiting");
    if (mine !== statusSeq) return;
    applyStatus(status, settles);
    return true;
  } catch (e) {
    if (mine !== statusSeq) return;
    document.getElementById("updated").textContent = "Status unavailable";
    reportError(e, "Status");
  }
}

// A saved setting or free-reset change alters what the planner decides: stop showing the old decisions at once
// and reload the recorded status (the server re-plans it with the new inputs).
function planInputsChanged() {
  state.updating = true;
  drawNow();
  return loadStatus();
}

async function loadHistory() {
  const mine = ++historySeq;
  const range = state.range;
  try {
    const history = await api.history(range);
    if (mine !== historySeq) return;
    syncClock(history.now);
    state.history = { ...history, range };
    renderHistory(state.history, state.settings, state.status);
  } catch (e) {
    if (mine === historySeq) reportError(e, "History");
  }
}

async function loadResets() {
  try {
    renderResets(await api.resets());
  } catch (e) {
    reportError(e, "Free resets");
  }
}

async function loadAudit() {
  try {
    renderAudit(await api.audit(50));
  } catch (e) {
    reportError(e, "Audit");
  }
}

async function loadSettings() {
  try {
    state.settings = await api.settings();
    renderSettings(state.settings, commit);
    // stop_at and allow_credits shape the Now badges and the chart guides.
    drawNow();
    if (state.history) renderHistory(state.history, state.settings, state.status);
  } catch (e) {
    reportError(e, "Settings");
  }
}

async function loadLedger() {
  try {
    const [rollup, ledger] = await Promise.all([api.rollup(), api.ledger({ limit: 500 })]);
    renderLedger(rollup, ledger);
  } catch (e) {
    reportError(e, "Ledger");
  }
}

const commit = makeCommit((saved) => Promise.all([loadSettings(), loadAudit(), saved ? planInputsChanged() : null]));

async function refresh() {
  const btn = document.getElementById("refresh-btn");
  if (btn.disabled) return;
  btn.disabled = true;
  btn.textContent = "Refreshing…";
  // Plans stay "updating" through the whole collection: polls that start meanwhile can't clear it.
  state.updating = true;
  drawNow();
  ++statusSeq; // status reads still in flight from before the click are discarded when they return
  refreshPhase = "collecting";
  try {
    await api.refresh();
    refreshPhase = "recorded";
  } catch (e) {
    if (e.status === 429) {
      refreshPhase = "waiting";
    } else {
      refreshPhase = null;
      reportError(e, "Refresh");
    }
  }
  try {
    const loaded = await loadStatus();
    if (refreshPhase) {
      await Promise.all([loadHistory(), loadResets()]);
      if (loaded) toast(refreshPhase === "recorded" ? "Readings refreshed." : "Latest readings loaded.");
    }
  } finally {
    refreshPhase = null;
    btn.disabled = false;
    btn.textContent = "Refresh";
  }
}

function start() {
  document.getElementById("refresh-btn").addEventListener("click", refresh);
  for (const button of document.querySelectorAll("[data-reload-page]")) {
    button.addEventListener("click", () => window.location.reload());
  }
  state.range = initHistory((range) => {
    state.range = range;
    loadHistory();
  });
  initResets(() => Promise.all([loadResets(), loadAudit(), planInputsChanged()]));
  initLedger(() => Promise.all([loadLedger(), loadAudit()]));

  // Status first: it sets the clock the countdowns use.
  loadStatus().then(() => Promise.all([loadSettings(), loadHistory(), loadResets(), loadAudit(), loadLedger()]));

  setInterval(() => {
    if (document.visibilityState === "visible") tickCountdowns();
  }, 30000);
  // Pick up new recorded snapshots (the recorder runs every 10 minutes).
  setInterval(() => {
    // Refresh reloads these sections itself. A poll would supersede its pending status response.
    if (document.visibilityState !== "visible" || refreshPhase) return;
    loadStatus();
    loadHistory();
    loadResets();
  }, 120000);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") tickCountdowns();
  });
}

start();
