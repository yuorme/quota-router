// "Now" card: one block per provider with window bars, badges and credits; then the plan per role.

import {
  badge,
  countdown,
  decisionBadge,
  el,
  groupName,
  localDateTime,
  localTime,
  number,
  parseTime,
  pct,
  providerClass,
  providerName,
  providerReasonLabel,
  sourceName,
  statusBadge,
  swatch,
  windowLabel,
} from "./fmt.js";

const DEFAULT_STOP = { five_hour: 95, weekly: 99, seven_day: 99 };

function settingEntry(settings, key) {
  return settings?.settings?.find((x) => x.key === key);
}

export function settingValue(settings, key) {
  const s = settingEntry(settings, key);
  return s ? s.value : undefined;
}

export function stopAt(settings, provider, window) {
  const s = settingEntry(settings, `providers.${provider}.stop_at.${window}`);
  if (s?.schedule) {
    const eff = s.schedule.effective;
    return typeof eff === "number" && Number.isFinite(eff) ? eff : null;
  }
  const v = s ? s.value : undefined;
  if (typeof v === "number" && Number.isFinite(v)) return v;
  return Object.hasOwn(DEFAULT_STOP, window) ? DEFAULT_STOP[window] : 100;
}

export function stopInfo(settings, provider, window, w = null) {
  if (w?.stop_at_schedule) {
    const eff = w.stop_at_schedule.effective;
    return {
      stop: typeof eff === "number" && Number.isFinite(eff) ? eff : null,
      schedule: w.stop_at_schedule,
    };
  }
  const s = settingEntry(settings, `providers.${provider}.stop_at.${window}`);
  if (s?.schedule) {
    const eff = s.schedule.effective;
    return {
      stop: typeof eff === "number" && Number.isFinite(eff) ? eff : null,
      schedule: s.schedule,
    };
  }
  return { stop: stopAt(settings, provider, window), schedule: null };
}

function allowCredits(settings, provider) {
  return settingValue(settings, `providers.${provider}.allow_credits`) === true;
}

function creditVetoReasons(p) {
  const reasons = [];
  for (const w of p.windows ?? []) {
    if (Number(w.used_percent) >= 100) reasons.push(`${windowLabel(w.name)} window at 100%`);
  }
  const d = p.details ?? {};
  if (d.ordinary_usage_allowed === false) reasons.push("vendor reports ordinary usage not allowed (credits only)");
  if (d.spend_control_reached === true) reasons.push("spend control reached");
  if (d.is_using_overage === true) reasons.push("using overage");
  return reasons;
}

function windowRow(p, w, settings) {
  const used = Number(w.used_percent);
  const { stop, schedule } = stopInfo(settings, p.provider, w.name, w);
  const fill = el("span", { class: "bar-fill" });
  fill.style.width = `${Math.max(0, Math.min(100, used))}%`;
  const bar = el(
    "span",
    {
      class: `bar ${providerClass(p.provider, w.group)}`,
      attrs: {
        role: "meter",
        "aria-valuemin": "0",
        "aria-valuemax": "100",
        "aria-valuenow": String(Number.isFinite(used) ? used : 0),
        "aria-label": `${sourceName(p.provider, w.group)} ${windowLabel(w.name)} used`,
      },
    },
    fill,
  );
  if (stop !== null && stop <= 100) {
    const title = schedule ? `stop_at ${pct(stop)} (${schedule.label})` : `stop_at ${pct(stop)}`;
    const tick = el("span", { class: "bar-stop", attrs: { title } });
    tick.style.left = `${stop}%`;
    bar.append(tick);
  }
  const resetText = w.resets_at
    ? `resets ${countdown(w.resets_at)} · ${localTime(w.resets_at)}`
    : "no reset time reported";
  const resetEl = el("span", { class: "window-reset", attrs: { "data-reset": w.resets_at ?? "" }, text: resetText });
  const sub = schedule
    ? el(
        "span",
        { class: "window-meta" },
        resetEl,
        el("span", {
          class: "window-stop",
          text: ` · stop ${stop !== null ? `${pct(stop)} (${schedule.label})` : schedule.label}`,
        }),
      )
    : resetEl;
  return el(
    "div",
    { class: "window-row" },
    el("span", { class: "window-label", text: windowLabel(w.name) }),
    bar,
    el("span", { class: "window-pct num", text: pct(used) }),
    sub,
  );
}

function providerBlock(p, settings) {
  const head = el(
    "div",
    { class: "provider-head" },
    swatch(p.provider),
    el("h3", { class: "provider-name", text: providerName(p.provider) }),
    statusBadge(p.status),
  );
  if (p.status !== "ok") {
    head.append(el("span", { class: "badge badge-serious", text: "hold", attrs: { title: "planner holds: reading not ok" } }));
  }
  const veto = creditVetoReasons(p);
  if (veto.length) {
    if (allowCredits(settings, p.provider)) {
      head.append(el("span", { class: "badge", text: "on credits", attrs: { title: veto.join("; ") } }));
    } else {
      head.append(el("span", { class: "badge badge-critical", text: "veto", attrs: { title: veto.join("; ") } }));
    }
  } else if (
    (p.windows ?? []).some((w) => {
      const { stop } = stopInfo(settings, p.provider, w.name, w);
      return stop !== null && Number(w.used_percent) >= stop;
    })
  ) {
    head.append(badge("at stop_at", "warn"));
  }

  const block = el("article", { class: "provider", attrs: { "aria-label": providerName(p.provider) } }, head);
  if (p.reason) block.append(el("p", { class: "provider-reason", text: providerReasonLabel(p.reason) }));
  if (veto.length && !allowCredits(settings, p.provider)) {
    block.append(el("p", { class: "provider-reason", text: `Veto: ${veto.join("; ")}.` }));
  }
  if (p.credits) {
    const c = p.credits;
    let text;
    if (c.unlimited) text = "Credits: unlimited";
    else if (c.balance !== null && c.balance !== undefined) text = `Credits balance: ${number(Number(c.balance), 2)}`;
    else text = c.has_credits ? "Credits: available" : "Credits: none";
    block.append(el("p", { class: "provider-credits", text, attrs: { title: c.balance ? `vendor value ${c.balance}` : null } }));
  }

  const windows = p.windows ?? [];
  if (!windows.length) {
    block.append(el("p", { class: "empty", text: "No windows reported." }));
    return block;
  }
  const groups = [];
  for (const w of windows) {
    let g = groups.find((x) => x.name === (w.group ?? null));
    if (!g) {
      g = { name: w.group ?? null, windows: [] };
      groups.push(g);
    }
    g.windows.push(w);
  }
  const showPools = groups.length > 1 || (groups[0].name && groups[0].name !== p.provider);
  for (const g of groups) {
    if (showPools && g.name) {
      block.append(el("p", { class: "pool-name" }, swatch(p.provider, g.name), groupName(p.provider, g.name)));
    }
    for (const w of g.windows) block.append(windowRow(p, w, settings));
  }
  if (p.observed_at) {
    block.append(el("p", { class: "small muted", text: `Read ${localDateTime(p.observed_at)} · ${p.source ?? ""}` }));
  }
  return block;
}

function planItem(plan, updating) {
  if (updating) {
    // A setting or free reset changed since this plan was made: don't show its old decision as current.
    return el(
      "li",
      { class: "plan" },
      el(
        "div",
        { class: "plan-head" },
        el("span", { class: "plan-role", text: plan.role }),
        el("span", {
          class: "badge plan-updating",
          text: "updating…",
          attrs: { title: "A change affects this plan; reloading the status." },
        }),
      ),
    );
  }
  const head = el(
    "div",
    { class: "plan-head" },
    el("span", { class: "plan-role", text: plan.role }),
    decisionBadge(plan.decision),
  );
  if (plan.decision === "run") {
    head.append(
      el("span", { class: "plan-pick" }, `${providerName(plan.provider)} · ${plan.model}${plan.effort ? ` · ${plan.effort}` : ""}`),
    );
  } else if (plan.decision === "wait") {
    const when = parseTime(plan.wait_until);
    head.append(
      el("span", {
        class: "plan-pick",
        attrs: { "data-reset": plan.wait_until ?? "" },
        text: when ? `until ${localTime(plan.wait_until)} (${countdown(plan.wait_until)})` : "until a running job ends",
      }),
    );
  }
  const li = el("li", { class: "plan" }, head);
  const reasons = plan.reasons ?? [];
  if (reasons.length) {
    li.append(
      el(
        "details",
        {},
        el("summary", { text: `Why (${reasons.length})` }),
        el("ul", {}, reasons.map((r) => el("li", { text: r }))),
      ),
    );
  }
  return li;
}

// `updating`: plan inputs changed and a fresh status is on its way, so plans show "updating…", not a decision.
export function renderNow(status, settings, updating = false) {
  const box = document.getElementById("now-providers");
  box.replaceChildren(...(status.providers ?? []).map((p) => providerBlock(p, settings)));
  if (!(status.providers ?? []).length) box.append(el("p", { class: "empty", text: "No readings recorded yet." }));

  const plansEl = document.getElementById("plans");
  const projectEl = document.getElementById("plans-project");
  const plans = status.plans;
  if (!Array.isArray(plans)) {
    plansEl.replaceChildren(el("li", { class: "empty", text: "No project configured ([web] project)." }));
    projectEl.textContent = "";
    return;
  }
  const project = plans.find((p) => p.project)?.project;
  projectEl.textContent = project ? `Project: ${project}` : "";
  plansEl.replaceChildren(...plans.map((p) => planItem(p, updating)));
  // A project error (for example an empty role) is shown as text first; "no roles" would hide it.
  if (status.plans_error) {
    plansEl.append(el("li", { class: "empty plans-error", text: `Project error: ${status.plans_error}` }));
  } else if (!plans.length) {
    plansEl.append(el("li", { class: "empty", text: "The project defines no roles." }));
  }
}

// Re-render countdown text in place, without rebuilding the card.
export function tickCountdowns(root = document) {
  for (const node of root.querySelectorAll("[data-reset]")) {
    const iso = node.getAttribute("data-reset");
    if (!iso) continue;
    if (node.classList.contains("window-reset")) {
      node.textContent = `resets ${countdown(iso)} · ${localTime(iso)}`;
    } else if (node.classList.contains("plan-pick")) {
      node.textContent = `until ${localTime(iso)} (${countdown(iso)})`;
    } else if (node.classList.contains("reset-in")) {
      node.textContent = countdown(iso);
    }
  }
}
