// "Settings" card: editable overrides with their source, a reset-to-config action, and recent audit entries.

import { api } from "./api.js";
import { auditJson, auditWhat } from "./audit.js";
import { el, localDateTime, providerName, reportError, settingLabel, swatch, toast, toastSaved, windowLabel } from "./fmt.js";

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
  if (tail[0] === "stop_at" && tail[1]) return `Stop new jobs at, ${windowLabel(tail[1])}`;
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

function settingRow(s, commit) {
  const id = `set-${s.key.replace(/[^a-z0-9]+/gi, "-")}`;
  const control = el("div", { class: "setting-control" });
  if (s.type === "bool") {
    const input = el("input", {
      attrs: { type: "checkbox", id, checked: s.value === true },
      on: { change: (ev) => commit(s.key, ev.target.checked, ev.target) },
    });
    control.append(el("label", { class: "check", attrs: { for: id } }, input));
  } else {
    const input = el("input", {
      attrs: {
        type: "number",
        id,
        value: s.value ?? "",
        min: "0",
        step: s.type === "int" ? "1" : "any",
        inputmode: s.type === "int" ? "numeric" : "decimal",
      },
      on: {
        change: (ev) => {
          const parsed = parseNumber(ev.target.value.trim(), s.type);
          if (parsed.error) {
            toast(`${labelOf(s.key)}: ${parsed.error}`, true);
            ev.target.value = s.value ?? "";
            return;
          }
          commit(s.key, parsed.value, ev.target);
        },
      },
    });
    control.append(input);
    // An empty unit keeps whole-number inputs aligned with the percent ones.
    control.append(el("span", { class: "setting-unit", text: s.type === "percent" ? "%" : "", attrs: { "aria-hidden": "true" } }));
  }
  const meta = el("div", { class: "setting-meta" }, sourceBadge(s.source), el("code", { text: settingLabel(s.key) }));
  if (s.source === "override") {
    meta.append(
      el("button", {
        class: "btn-link",
        text: "Reset to config",
        attrs: { type: "button", "aria-label": `Reset ${settingLabel(s.key)} to config` },
        on: { click: (ev) => commit(s.key, null, ev.target) },
      }),
    );
  }
  return el(
    "div",
    { class: "setting" },
    el("label", { class: "setting-label", text: labelOf(s.key), attrs: { for: id } }),
    control,
    meta,
  );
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
  box.replaceChildren();
  for (const g of names) {
    const head = el("h3", { class: "settings-group" });
    if (g !== "general") head.append(swatch(g));
    head.append(g === "general" ? "General" : providerName(g));
    box.append(head, ...groups.get(g).map((s) => settingRow(s, commit)));
  }
  if (!names.length) box.append(el("p", { class: "empty", text: "No editable settings." }));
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
  return async (key, value, control) => {
    if (control) control.disabled = true;
    let saved = false;
    try {
      const response = await api.patchSetting(key, value);
      saved = true;
      toastSaved(value === null ? `${settingLabel(key)} reset to config.` : `${settingLabel(key)} saved.`, response);
    } catch (e) {
      reportError(e);
    }
    try {
      await after(saved);
    } finally {
      if (control) control.disabled = false;
    }
  };
}
