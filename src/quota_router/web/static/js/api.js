// JSON API client. Every mutating request carries the page token as X-QR-Token.

const TOKEN = document.querySelector('meta[name="qr-token"]')?.content ?? "";

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function request(method, path, body) {
  const headers = { Accept: "application/json" };
  const init = { method, headers, credentials: "same-origin", cache: "no-store" };
  if (method !== "GET") {
    headers["X-QR-Token"] = TOKEN;
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body ?? {});
  }
  let res;
  try {
    res = await fetch(path, init);
  } catch {
    throw new ApiError("Can't reach the quota-router server.", 0);
  }
  let data = null;
  const text = await res.text();
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      throw new ApiError(`Unexpected reply from ${path} (HTTP ${res.status}).`, res.status);
    }
  }
  if (!res.ok) {
    const msg = data && typeof data.error === "string" ? data.error : `HTTP ${res.status}`;
    throw new ApiError(msg, res.status);
  }
  return data;
}

function qs(params) {
  const parts = [];
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(v)}`);
  }
  return parts.length ? `?${parts.join("&")}` : "";
}

export const api = {
  status: () => request("GET", "/api/status"),
  refresh: () => request("POST", "/api/refresh", {}),
  history: (range) => request("GET", `/api/history${qs({ range })}`),
  resets: () => request("GET", "/api/resets"),
  addFreeReset: (body) => request("POST", "/api/free-resets", body),
  useFreeReset: (provider) => request("POST", "/api/free-resets/use", { provider }),
  settings: () => request("GET", "/api/settings"),
  patchSetting: (key, value) => request("PATCH", "/api/settings", { key, value }),
  audit: (limit = 50) => request("GET", `/api/audit${qs({ limit })}`),
  ledger: (params = {}) => request("GET", `/api/ledger${qs(params)}`),
  rollup: (repo) => request("GET", `/api/ledger/rollup${qs({ repo })}`),
  addLedger: (body) => request("POST", "/api/ledger", body),
  patchLedger: (id, body) => request("PATCH", `/api/ledger/${encodeURIComponent(id)}`, body),
  deleteLedger: (id) => request("DELETE", `/api/ledger/${encodeURIComponent(id)}`),
};
