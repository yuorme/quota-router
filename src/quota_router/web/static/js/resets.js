// "Free resets" card: the free-reset inventory and its add/use forms. Window resets are on the usage history chart.

import { api } from "./api.js";
import {
  countdown,
  el,
  fromLocalInput,
  localTime,
  nowMs,
  parseTime,
  providerName,
  reportError,
  swatch,
  toast,
  toastSaved,
} from "./fmt.js";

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
      reportError(e);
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
      reportError(e);
    } finally {
      btn.disabled = false;
    }
  });
}
