// "Settings" card: editable overrides with their source, a reset-to-config action, and recent audit entries.

import { api, ApiError } from "./api.js";
import { auditJson, auditWhat } from "./audit.js";
import { el, isLongWindow, localDateTime, providerName, reportError, settingLabel, swatch, toast, toastSaved, windowLabel } from "./fmt.js";

const ORDER = ["claude", "codex", "gemini", "general"];

function groupOf(key) {
  const parts = key.split(".");
  if (parts[0] === "providers" && parts[1]) return parts[1];
  if (["claude", "codex", "gemini"].includes(parts[0])) return parts[0];
  return "general";
}

function labelOf(key) {
  const parts = key.split(".");
  const tail = parts[0] === "providers" ? parts.slice(2) : parts.slice(1);
  const name = tail.join(".");
  if (name === "probe") return "Headless probe (spends a little quota per run)";
  if (name === "allow_credits") return "Allow spending credits";
  if (name === "max_concurrent") return "Max concurrent jobs";
  if (name === "orchestrator_floor.reserve") return "Orchestrator reserve";
  if (tail[0] === "stop_at" && tail[1]) return `Stop new jobs at, ${windowLabel(tail.slice(1).join("."))}`;
  return name || key;
}

function sourceBadge(source) {
  const cls = source === "override" ? "badge src-override" : "badge";
  return el("span", { class: cls, text: source ?? "default" });
}

function parseNumber(raw, type) {
  if (raw === "") return { error: "Enter a number." };
  const n = Number(raw);
  if (!Number.isFinite(n)) return { error: "Enter a finite number." };
  if (n < 0) return { error: "Must be 0 or more." };
  if (type === "int" && !Number.isInteger(n)) return { error: "Must be a whole number." };
  return { value: n };
}

function settingRow(s, commit, bothWeekKeys) {
  // Only expose the config spelling when this provider has two distinct 7D controls.
  const windowKey = s.key.split(".").slice(3).join(".");
  const suffix = bothWeekKeys && isLongWindow(windowKey) ? ` (${windowKey})` : "";
  const label = labelOf(s.key) + suffix;
  const displayKey = settingLabel(s.key) + suffix;
  const save = (value, control) => commit(s.key, value, control, displayKey);
  const id = `set-${s.key.replace(/[^a-z0-9]+/gi, "-")}`;
  const control = el("div", { class: "setting-control" });
  if (s.type === "bool") {
    const input = el("input", {
      attrs: { type: "checkbox", id, checked: s.value === true },
      on: { change: (ev) => save(ev.target.checked, ev.target) },
    });
    control.append(el("label", { class: "check", attrs: { for: id } }, input));
  } else {
    // A scheduled limit is a hint. Typing that same number must still commit a fixed override.
    const initial = s.schedule ? "" : s.value ?? "";
    const inputAttrs = {
      type: "number",
      id,
      value: initial,
      min: "0",
      step: s.type === "int" ? "1" : "any",
      inputmode: s.type === "int" ? "numeric" : "decimal",
    };
    if (s.schedule) inputAttrs.placeholder = s.schedule.effective ?? s.schedule.label;
    const input = el("input", {
      attrs: inputAttrs,
      on: {
        change: (ev) => {
          const parsed = parseNumber(ev.target.value.trim(), s.type);
          if (parsed.error) {
            toast(`${label}: ${parsed.error}`, true);
            ev.target.value = ev.target.getAttribute("value");
            return;
          }
          save(parsed.value, ev.target);
        },
      },
    });
    control.append(input);
    // An empty unit keeps whole-number inputs aligned with the percent ones.
    control.append(el("span", { class: "setting-unit", text: s.type === "percent" ? "%" : "", attrs: { "aria-hidden": "true" } }));
  }
  const meta = el("div", { class: "setting-meta" }, sourceBadge(s.source), el("code", { text: displayKey }));
  if (s.schedule) {
    const sc = s.schedule;
    const note = sc.effective !== null && sc.effective !== undefined
      ? `schedule: ${sc.effective}% today (${sc.label}, max ${sc.max}%)`
      : `schedule: ${sc.label} (day unknown)`;
    meta.append(el("span", { class: "setting-schedule", text: note }));
  }
  if (s.source === "override") {
    meta.append(
      el("button", {
        class: "btn-link",
        text: "Reset to config",
        attrs: { type: "button", "aria-label": `Reset ${displayKey} to config` },
        on: { click: (ev) => save(null, ev.target) },
      }),
    );
  }
  return el(
    "div",
    { class: "setting", attrs: { "data-setting": s.key } },
    el("label", { class: "setting-label", text: label, attrs: { for: id } }),
    control,
    meta,
  );
}

function editing(row) {
  const input = row.querySelector("input");
  const reset = row.querySelector("button");
  if (input === document.activeElement || reset === document.activeElement || input.disabled || reset?.disabled) return true;
  return input.getAttribute("type") === "number" && input.value !== input.getAttribute("value");
}

export function renderSettings(data, commit) {
  document.getElementById("settings-path").textContent = data.overrides_path
    ? `Changes are saved to ${data.overrides_path}, layered over config.toml.`
    : "";
  const groups = new Map();
  for (const s of data.settings ?? []) {
    const g = groupOf(s.key);
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(s);
  }
  const names = [...groups.keys()].sort((a, b) => {
    const ia = ORDER.indexOf(a);
    const ib = ORDER.indexOf(b);
    return (ia < 0 ? 98 : ia) - (ib < 0 ? 98 : ib);
  });
  const box = document.getElementById("settings-list");
  // Keep active controls attached so a poll cannot blur them or discard a draft.
  const rowsByKey = new Map([...box.querySelectorAll("[data-setting]")].map((row) => [row.getAttribute("data-setting"), row]));
  const editingForm = [...rowsByKey.values()].some(editing);
  if (!editingForm) box.replaceChildren();
  for (const g of names) {
    const head = el("h3", { class: "settings-group" });
    if (g !== "general") head.append(swatch(g));
    head.append(g === "general" ? "General" : providerName(g));
    const rows = groups.get(g);
    const keys = new Set(rows.map((s) => s.key));
    const bothWeekKeys = keys.has(`providers.${g}.stop_at.weekly`) && keys.has(`providers.${g}.stop_at.seven_day`);
    if (!editingForm) box.append(head);
    for (const s of rows) {
      const old = rowsByKey.get(s.key);
      if (editingForm && (!old || editing(old))) continue;
      const row = settingRow(s, commit, bothWeekKeys);
      if (editingForm) old.replaceChildren(...row.childNodes);
      else box.append(row);
    }
  }
  if (!editingForm && !names.length) box.append(el("p", { class: "empty", text: "No editable settings." }));
}

export function renderAudit(data) {
  const list = document.getElementById("audit-list");
  const entries = (data.entries ?? []).slice(0, 12);
  list.replaceChildren(
    ...entries.map((e) =>
      el(
        "li",
        {},
        el("time", { attrs: { datetime: e.at }, text: localDateTime(e.at) }),
        ` · ${e.actor} · ${auditWhat(e)}`,
        el("details", { class: "audit-json" }, el("summary", { text: "Details" }), el("pre", { text: auditJson(e) })),
      ),
    ),
  );
  if (!entries.length) list.append(el("li", { class: "empty", text: "No changes recorded." }));
}

// `after(saved)` reloads what the change touches; `saved` is false when the PATCH failed (nothing changed).
export function makeCommit(after) {
  return async (key, value, control, displayKey) => {
    control.disabled = true;
    let saved = false;
    try {
      const response = await api.patchSetting(key, value);
      saved = true;
      toastSaved(value === null ? `${displayKey} reset to config.` : `${displayKey} saved.`, response);
    } catch (e) {
      if (e instanceof ApiError && e.status === 400) {
        // Override validation may prefix the policy error with the file path and the same key.
        const detail = e.message.split(`: ${key}: `).at(-1);
        const message = detail.startsWith(key + " ") || detail.startsWith(key + ": ")
          ? displayKey + detail.slice(key.length)
          : `${displayKey}: ${detail}`;
        toast(message, true);
      } else {
        reportError(e);
      }
    }
    // Restore a rejected edit immediately, even if the next GET fails or another poll supersedes it.
    if (control.getAttribute("type") === "number") {
      if (saved) control.setAttribute("value", control.value);
      else control.value = control.getAttribute("value");
    } else if (control.getAttribute("type") === "checkbox" && !saved) {
      control.checked = !control.checked;
    }
    control.disabled = false;
    after(saved);
  };
}
