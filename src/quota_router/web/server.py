"""The web server: static files from `static/` and the JSON API under `/api/`. Binds 127.0.0.1 only.

Threat model: other sites open in the user's browser can send requests to this server, and DNS rebinding can
point a foreign name at 127.0.0.1. So every request must carry an allowed `Host` (127.0.0.1:<port>,
localhost:<port>, or a `[web] allowed_hosts` entry) or gets 421. Mutations (POST, PATCH, DELETE) also need:
the `X-QR-Token` header equal to the token generated at start (403); an `Origin`, when present, equal to the
request's own scheme and host (403); a JSON body (`Content-Type: application/json`, 415) of at most 64 KiB
(413). There are no CORS headers, so other origins can't read responses. Every response carries a strict CSP,
`X-Content-Type-Options: nosniff` and `Cache-Control: no-store`.

The page gets the token from `<meta name="qr-token" content="{{QR_TOKEN}}">` in index.html, filled in when it is
served. The token is also saved (mode 0600) as `web-token` in the state directory.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .. import history, ledger, pace, store
from ..commands import PLANNER_ERRORS, Paths, UsageError, _plan_role
from ..config import Config, ConfigError, default_state_dir, load_layers, parse_config
from ..free_resets import (
    FreeReset,
    FreeResetError,
    add_free_reset,
    load_free_resets,
    parse_time,
    use_free_reset,
)
from ..model import SCHEMA_VERSION, ProviderReport, finalize, iso, report_to_dict, unknown
from ..overrides import OverrideError, schedule_dict, set_override, settings, validate
from ..planner import plan_to_dict
from ..policy import PROVIDER_NAMES, SCHEDULE_PROVIDER, SCHEDULE_WINDOW, DailySchedule, ProviderPolicy, reached
from ..project import load_project
from ..sensors import Sensor, collect_at
from ..sensors._proc import write_private_file
from ..sensors._validate import ParseError, loads

HERE = Path(__file__).parent
STATIC_DIR = HERE / "static"
DEMO_DIR = HERE / "demo"
TOKEN_PLACEHOLDER = "{{QR_TOKEN}}"
TOKEN_FILE = "web-token"
MAX_BODY = 64 * 1024
BIND_HOST = "127.0.0.1"
DEFAULT_LIMIT = {"audit": 50, "ledger": 100}
MAX_LIMIT = 1000

CSP = "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webmanifest": "application/manifest+json",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}
MUTATIONS = ("POST", "PATCH", "DELETE")
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")


class ApiError(Exception):
    def __init__(self, status: int, message: str, *, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def new_token() -> str:
    return secrets.token_urlsafe(32)


def save_token(token: str, state_dir: Path | None = None) -> Path:
    state_dir = state_dir or default_state_dir()
    if not state_dir.exists():
        state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = state_dir / TOKEN_FILE
    write_private_file(path, (token + "\n").encode("ascii"))
    return path


def _now() -> datetime:
    """Full precision: refresh times are stored and ordered against `record` batches, which keep microseconds
    too. Responses round to whole seconds (`_shown`)."""
    return datetime.now(UTC)


def _shown(dt: datetime) -> str | None:
    return iso(dt.replace(microsecond=0))


def _has_schedules(cfg: Config) -> bool:
    return any(isinstance(v, DailySchedule) for p in cfg.providers.values() for v in p.stop_at.values())


@dataclass
class App:
    """Everything a request needs. `sensors`, `clock`, `paths` and `db_path` are seams for tests."""

    config_path: str | Path | None
    token: str
    demo: bool = False
    sensors: dict[str, Sensor] | None = None
    clock: Callable[[], datetime] = _now
    paths: Paths = field(default_factory=Paths.default)
    db_path: Path | None = None
    allowed_hosts: frozenset[str] = frozenset()
    static_dir: Path = STATIC_DIR
    demo_dir: Path = DEMO_DIR
    quiet: bool = True
    refresh_lock: threading.Lock = field(default_factory=threading.Lock)
    refresh_done: threading.Event | None = None

    # --- helpers ---------------------------------------------------------------------------------------

    def layers(self):
        try:
            return load_layers(self.config_path)
        except ConfigError as e:
            raise ApiError(500, f"config error: {e}") from e

    def db(self):
        return store.opened(self.db_path)

    # --- status ----------------------------------------------------------------------------------------

    def status_document(self, cfg: Config, reports: list[ProviderReport], recorded: dict, now: datetime) -> dict:
        providers = []
        for r in reports:
            doc = report_to_dict(r)
            policy = cfg.providers.get(r.provider, ProviderPolicy())
            doc["allow_credits"] = policy.allow_credits
            for w, w_doc in zip(r.windows, doc["windows"], strict=True):
                schedule = policy.schedule_for(w.name)
                if schedule is None:
                    limit = policy.stop_for(w.name)
                else:
                    info = schedule_dict(r.provider, w.name, schedule, {r.provider: r}, now)
                    w_doc["stop_at_schedule"] = info
                    limit = info["effective"]
                w_doc["stop_at"] = limit
                w_doc["stop_at_reached"] = limit is not None and reached(w.used_percent, limit)
            at = recorded.get(r.provider)
            doc["recorded_at"] = None if at is None else _shown(at)
            providers.append(doc)
        out: dict = {"now": _shown(now), "schema_version": SCHEMA_VERSION, "providers": providers}
        if cfg.web_project is not None:
            out["plans"], error = self.plans(cfg, reports, now)
            if error:
                out["plans_error"] = error
        return out

    def plans(self, cfg: Config, reports: list[ProviderReport], now: datetime) -> tuple[list[dict], str | None]:
        """Each role's plan for `[web] project`, from the given reports. A project error is reported, not
        raised, so the rest of the page still works. Pace is read once, from the database the page reads
        (`db_path`), and shared by every role."""
        try:
            project = load_project(cfg.web_project)
            by_provider = {r.provider: r for r in reports}
            free = load_free_resets(self.paths.free_resets)
            db = self.db_path or store.default_db_path()
            assessed, _ = pace.collect(db, reports, cfg.providers, free, cfg.pace, now)
            by_key = pace.pace_map(assessed)
            out = []
            for name in project.roles:
                p, _ = _plan_role(
                    project,
                    name,
                    [],
                    cfg,
                    now,
                    None,
                    self.paths,
                    reports=by_provider,
                    check_groups=False,
                    pace_by_key=by_key,
                )
                d = plan_to_dict(p)
                out.append(
                    {
                        "project": str(project.path),
                        "role": name,
                        "decision": d["decision"],
                        "provider": d["provider"],
                        "model": d["model"],
                        "effort": d["effort"],
                        "wait_until": d["wait_until"],
                        "reasons": d["reasons"],
                    }
                )
            return out, None
        except (*PLANNER_ERRORS, UsageError) as e:
            return [], str(e)

    def recorded_reports(self, cfg: Config, now: datetime) -> tuple[list[ProviderReport], dict[str, datetime]]:
        """The latest recorded report per provider, re-finalized against now (so old readings turn stale)."""
        with self.db() as conn:
            latest = store.latest_reports(conn, PROVIDER_NAMES)
        reports, recorded = [], {}
        for name in PROVIDER_NAMES:
            rec = latest.get(name)
            if rec is None:
                reports.append(unknown(name, "store", "no recorded snapshot; run `quota-router record`"))
                continue
            reports.append(finalize(rec.report, now, cfg.max_age_seconds))
            recorded[name] = rec.recorded_at
        return reports, recorded

    def get_status(self, query: dict) -> dict:
        if _one(query, "after_refresh", "0") == "1":
            # Wait only for the collection in progress when this request arrived.
            with self.refresh_lock:
                done = self.refresh_done
            if done is not None:
                done.wait()
        cfg = self.layers().config
        now = self.clock()
        reports, recorded = self.recorded_reports(cfg, now)
        return self.status_document(cfg, reports, recorded, now)

    def post_refresh(self, body: dict) -> dict:
        _no_fields(body)
        with self.refresh_lock:
            if self.refresh_done is not None:
                raise ApiError(429, "a refresh is already running")
            self.refresh_done = threading.Event()
        try:
            cfg = self.layers().config
            reports, at = collect_at(cfg, None, None, self.sensors, clock=self.clock)
            with self.db() as conn:
                store.record(conn, reports, at)
            return self.status_document(cfg, reports, {r.provider: at for r in reports}, at)
        finally:
            with self.refresh_lock:
                self.refresh_done.set()
                self.refresh_done = None

    # --- history and resets ----------------------------------------------------------------------------

    def get_history(self, query: dict) -> dict:
        rng = _one(query, "range", "24h")
        if rng not in history.RANGES:
            raise ApiError(400, f"range must be one of {', '.join(history.RANGES)}")
        now = self.clock()
        start = now - history.RANGES[rng]
        since = min(start, now - history.LOOKBACK)
        with self.db() as conn, store.read_view(conn):  # one snapshot: a record batch can't land in between
            points = store.window_points(conn, since, now)
            credits = store.credit_points(conn, start, now)
            latest = store.latest_window_keys(conn, PROVIDER_NAMES)
        return {
            "now": _shown(now),
            "range": rng,
            "series": history.series(points, start, now, latest),
            "credits": history.credit_series(credits, start),
        }

    def free_resets(self) -> list[dict]:
        try:
            resets = load_free_resets(self.paths.free_resets)
        except FreeResetError as e:
            raise ApiError(500, str(e)) from e
        return [free_reset_dict(r, self.clock()) for r in resets]

    def get_resets(self, query: dict) -> dict:
        cfg = self.layers().config
        now = self.clock()
        reports, _ = self.recorded_reports(cfg, now)
        windows = [
            {
                "provider": r.provider,
                "group": w.group,
                "window": w.name,
                "used_percent": w.used_percent,
                "resets_at": iso(w.resets_at),
            }
            for r in reports
            for w in r.windows
        ]
        windows.sort(key=lambda w: (w["resets_at"] is None, w["resets_at"] or ""))
        return {"now": _shown(now), "windows": windows, "free_resets": self.free_resets()}

    def post_free_reset(self, body: dict) -> dict:
        _only(body, {"provider", "expires_at", "note"}, {"provider", "expires_at"})
        provider = body["provider"]
        if provider not in PROVIDER_NAMES:
            raise ApiError(400, f"provider must be one of {', '.join(PROVIDER_NAMES)}")
        note = body.get("note")
        if note is not None and (not isinstance(note, str) or len(note) > 500):
            raise ApiError(400, "note must be a string of at most 500 characters")
        if not isinstance(body["expires_at"], str):
            raise ApiError(400, "expires_at must be an ISO 8601 time with a UTC offset")
        now = self.clock()
        try:
            expires = parse_time(body["expires_at"], "expires_at")
            if expires <= now:
                raise ApiError(400, f"expires_at {iso(expires)} is already past")
            entry = FreeReset(provider, expires, note or None)

            def then(saved: FreeReset) -> dict:
                out = free_reset_dict(saved, now)
                return self.with_audit(out, "free_resets.add", f"free_resets/{saved.provider}", None, out)

            return add_free_reset(self.paths.free_resets, entry, then=then)
        except FreeResetError as e:
            raise ApiError(400, str(e)) from e

    def post_free_reset_use(self, body: dict) -> dict:
        _only(body, {"provider"}, {"provider"})
        if body["provider"] not in PROVIDER_NAMES:
            raise ApiError(400, f"provider must be one of {', '.join(PROVIDER_NAMES)}")
        now = self.clock()
        result: dict = {}

        def then(used: FreeReset) -> None:
            out = free_reset_dict(used, now)
            result.update(self.with_audit(out, "free_resets.use", f"free_resets/{used.provider}", out, None))

        try:
            use_free_reset(self.paths.free_resets, body["provider"], now, then=then)
        except FreeResetError as e:
            raise ApiError(400, str(e)) from e
        return result

    # --- settings and audit ----------------------------------------------------------------------------

    def _schedule_context(
        self, cfg: Config, raw: dict | None = None
    ) -> tuple[dict[str, ProviderReport] | None, datetime | None]:
        has = _has_schedules(cfg) or (raw is not None and _has_schedules(parse_config(raw)))
        if not has:
            return None, None
        now = self.clock()
        try:
            reports, _ = self.recorded_reports(cfg, now)
        except Exception:
            # History only enriches the display and audit. The override file is independent of it.
            return None, None
        return {r.provider: r for r in reports}, now

    def get_settings(self, query: dict) -> dict:
        layers = self.layers()
        reports, now = self._schedule_context(layers.config)
        return {
            "settings": settings(layers.raw, layers.overrides, layers.config, reports=reports, now=now),
            "overrides_path": str(layers.overrides_path),
        }

    def patch_settings(self, body: dict) -> dict:
        _only(body, {"key", "value"}, {"key", "value"})
        key = body["key"]
        if not isinstance(key, str):
            raise ApiError(400, "key must be a string")
        layers = self.layers()
        raw, path = layers.raw, str(layers.overrides_path)
        if key not in {s["key"] for s in settings(raw, layers.overrides, layers.config)}:
            raise ApiError(400, f"{key}: not an editable key")
        reports, now = None, None
        if key == f"providers.{SCHEDULE_PROVIDER}.stop_at.{SCHEDULE_WINDOW}":
            reports, now = self._schedule_context(layers.config, raw)

        def setting(values: dict) -> dict:
            cfg = validate(raw, values, parse_config, path) if values else parse_config(raw)
            return next(s for s in settings(raw, values, cfg, reports=reports, now=now) if s["key"] == key)

        def then(old_values: dict, new_values: dict) -> dict:
            # Runs under the overrides lock, after the write: old and new are this update's own.
            before, after = setting(old_values), setting(new_values)
            action = "settings.set" if body["value"] is not None else "settings.clear"
            old = {"value": before["value"], "source": before["source"]}
            if "schedule" in before:
                old["schedule"] = before["schedule"]
            new = {"value": after["value"], "source": after["source"]}
            if "schedule" in after:
                new["schedule"] = after["schedule"]
            return self.with_audit(after, action, key, old, new)

        try:
            return set_override(layers.overrides_path, raw, key, body["value"], parse_config, then=then)
        except OverrideError as e:
            raise ApiError(400, str(e)) from e

    def audit(self, action: str, target: str | None, old: object, new: object) -> None:
        with self.db() as conn, store.transaction(conn):
            store.add_audit(conn, at=self.clock(), actor="web", action=action, target=target, old=old, new=new)

    def with_audit(self, response: dict, action: str, target: str | None, old: object, new: object) -> dict:
        """Write the audit row for a change already saved to its file. The file is the source of truth: if the
        audit insert fails, the change stands and the response carries `audit_error` (also logged)."""
        try:
            self.audit(action, target, old, new)
        except Exception as e:
            message = f"change saved, but its audit entry was not written ({type(e).__name__})"
            sys.stderr.write(f"quota-router web: {action} {target}: {message}: {e}\n")
            return {**response, "audit_error": message}
        return response

    def get_audit(self, query: dict) -> dict:
        limit = _limit(query, DEFAULT_LIMIT["audit"])
        with self.db() as conn:
            return {"entries": store.list_audit(conn, limit)}

    # --- ledger ----------------------------------------------------------------------------------------

    def get_ledger(self, query: dict) -> dict:
        repo = _one(query, "repo", None) or None
        pr = _int(query, "pr")
        limit = _limit(query, DEFAULT_LIMIT["ledger"])
        with self.db() as conn:
            return {"entries": ledger.entries(conn, repo=repo, pr=pr, limit=limit)}

    def get_rollup(self, query: dict) -> dict:
        repo = _one(query, "repo", None) or None
        with self.db() as conn:
            return {"prs": ledger.rollup(conn, repo=repo)}

    def post_ledger(self, body: dict) -> dict:
        cfg = self.layers().config
        with self.db() as conn:
            return ledger.add(conn, body, prices=cfg.prices, now=self.clock(), actor="web")

    def get_ledger_entry(self, entry_id: int, query: dict) -> dict:
        with self.db() as conn:
            return ledger.get(conn, entry_id)

    def patch_ledger(self, entry_id: int, body: dict) -> dict:
        cfg = self.layers().config
        with self.db() as conn:
            return ledger.edit(conn, entry_id, body, prices=cfg.prices, now=self.clock(), actor="web")

    def delete_ledger(self, entry_id: int, body: dict) -> dict:
        _no_fields(body)
        with self.db() as conn:
            return ledger.delete(conn, entry_id, now=self.clock(), actor="web")

    # --- routing ---------------------------------------------------------------------------------------

    def route(self, method: str, path: str, query: dict, body: dict) -> tuple[int, object]:
        if self.demo:
            return self.demo_route(method, path, query, body)
        routes: dict[tuple[str, str], Callable] = {
            ("GET", "/api/status"): self.get_status,
            ("POST", "/api/refresh"): self.post_refresh,
            ("GET", "/api/history"): self.get_history,
            ("GET", "/api/resets"): self.get_resets,
            ("POST", "/api/free-resets"): self.post_free_reset,
            ("POST", "/api/free-resets/use"): self.post_free_reset_use,
            ("GET", "/api/settings"): self.get_settings,
            ("PATCH", "/api/settings"): self.patch_settings,
            ("GET", "/api/audit"): self.get_audit,
            ("GET", "/api/ledger"): self.get_ledger,
            ("POST", "/api/ledger"): self.post_ledger,
            ("GET", "/api/ledger/rollup"): self.get_rollup,
        }
        handler = routes.get((method, path))
        try:
            if handler is not None:
                arg = query if method == "GET" else body
                return (201 if method == "POST" and path == "/api/ledger" else 200), handler(arg)
            m = re.fullmatch(r"/api/ledger/(\d{1,15})", path)
            if m:
                entry_id = int(m.group(1))
                entry_routes = {"GET": (self.get_ledger_entry, query), "PATCH": (self.patch_ledger, body)}
                entry_routes["DELETE"] = (self.delete_ledger, body)
                if method in entry_routes:
                    fn, arg = entry_routes[method]
                    return 200, fn(entry_id, arg)
                raise ApiError(405, "method not allowed")
            if any(p == path for _, p in routes):
                raise ApiError(405, "method not allowed")
            raise ApiError(404, "not found")
        except ledger.LedgerError as e:
            raise ApiError(400, str(e)) from e
        except LookupError as e:
            raise ApiError(404, str(e)) from e

    def demo_route(self, method: str, path: str, query: dict, body: dict) -> tuple[int, object]:
        """Demo mode: each GET endpoint answers from demo/<name>.json; mutations echo their body."""
        if method != "GET":
            return 200, body
        name = path.removeprefix("/api/").replace("/", "_")
        if not SAFE_SEGMENT.fullmatch(name):
            raise ApiError(404, "not found")
        candidates = [name, name.replace("_", "-")]
        if name == "history":
            rng = _one(query, "range", "24h")
            if rng in history.RANGES:
                candidates = [f"history_{rng}", f"history-{rng}", "history"]
        for candidate in candidates:
            path_ = self.demo_dir / f"{candidate}.json"
            if path_.is_file():
                try:
                    return 200, loads(path_.read_bytes())
                except ParseError as e:
                    raise ApiError(500, f"demo fixture {path_.name} is not valid JSON") from e
        raise ApiError(404, f"no demo fixture for {path}")

    # --- static files ----------------------------------------------------------------------------------

    def static(self, path: str) -> tuple[bytes, str] | None:
        rel = path.lstrip("/") or "index.html"
        rel = rel.removeprefix("static/")
        parts = rel.split("/")
        if not all(SAFE_SEGMENT.fullmatch(p) for p in parts):
            return None
        ctype = CONTENT_TYPES.get(Path(parts[-1]).suffix.lower())
        if ctype is None:
            return None
        root = self.static_dir.resolve()
        target = (root / rel).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        data = target.read_bytes()
        if rel == "index.html":
            data = data.replace(TOKEN_PLACEHOLDER.encode(), self.token.encode("ascii"))
        return data, ctype


def free_reset_dict(r: FreeReset, now: datetime) -> dict:
    expires = iso(r.expires_at)
    digest = hashlib.sha256(f"{r.provider}|{expires}|{r.note or ''}".encode()).hexdigest()[:12]
    return {
        "id": digest,
        "provider": r.provider,
        "expires_at": expires,
        "note": r.note,
        "expired": r.expires_at <= now,
    }


def _one(query: dict, key: str, default):
    values = query.get(key)
    if not values:
        return default
    if len(values) > 1:
        raise ApiError(400, f"{key} given more than once")
    return values[0]


def _int(query: dict, key: str) -> int | None:
    value = _one(query, key, None)
    if value in (None, ""):
        return None
    if not value.isdigit() or len(value) > 15:
        raise ApiError(400, f"{key} must be a whole number")
    return int(value)


def _limit(query: dict, default: int) -> int:
    value = _int(query, "limit")
    if value is None:
        return default
    if not 1 <= value <= MAX_LIMIT:
        raise ApiError(400, f"limit must be from 1 to {MAX_LIMIT}")
    return value


def _only(body: object, allowed: set[str], required: set[str]) -> None:
    if not isinstance(body, dict):
        raise ApiError(400, "body must be a JSON object")
    for key in body:
        if key not in allowed:
            raise ApiError(400, f"unknown field {key!r}")
    for key in required:
        if key not in body:
            raise ApiError(400, f"{key} is required")


def _no_fields(body: object) -> None:
    if body not in ({}, None):
        raise ApiError(400, "this endpoint takes no body")


class Handler(BaseHTTPRequestHandler):
    server_version = "quota-router"
    sys_version = ""
    timeout = 30  # seconds for a client to send its request

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, format: str, *args) -> None:
        if not self.app.quiet:
            sys.stderr.write(f"{self.address_string()} - {format % args}\n")

    def do_GET(self) -> None:
        self.handle_request("GET")

    def do_POST(self) -> None:
        self.handle_request("POST")

    def do_PATCH(self) -> None:
        self.handle_request("PATCH")

    def do_DELETE(self) -> None:
        self.handle_request("DELETE")

    def do_PUT(self) -> None:
        self.handle_request("PUT")

    def do_HEAD(self) -> None:
        self.handle_request("HEAD")

    def do_OPTIONS(self) -> None:
        self.handle_request("OPTIONS")

    # --- responses -------------------------------------------------------------------------------------

    def end_headers(self) -> None:
        """Every response, including http.server's own error replies (400, 414, 431, 501, ...), carries the
        security headers: they are added here, on the one path all responses take."""
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """http.server's error replies (malformed request lines, oversized headers, unknown methods) as JSON."""
        try:
            phrase = HTTPStatus(code).phrase
        except ValueError:
            phrase = "error"
        self.log_error("code %d, message %s", code, message)
        self.error(code, phrase)

    def send(self, status: int, data: bytes, ctype: str) -> None:
        if self.request_version == "HTTP/0.9":
            # http.server answers HTTP/0.9 requests, and request lines whose version it could not parse, with a
            # bare body: no status line and no headers. Reply with a full HTTP/1.0 response instead.
            self.request_version = "HTTP/1.0"
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_json(self, status: int, payload: object) -> None:
        self.send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def error(self, status: int, message: str, *, code: str | None = None) -> None:
        self.close_connection = True
        payload = {"error": message}
        if code is not None:
            payload["code"] = code
        self.send_json(status, payload)

    # --- checks ----------------------------------------------------------------------------------------

    def header_values(self, name: str) -> list[str]:
        """Every value of one header. Python 3.13 sets `self.headers` to a plain dict for HTTP/0.9 request lines,
        which has no `get_all`; that reads as no headers at all."""
        get_all = getattr(self.headers, "get_all", None)
        return (get_all(name) or []) if get_all else []

    def host(self) -> str | None:
        hosts = self.header_values("Host")
        if len(hosts) != 1:
            return None
        host = hosts[0].strip().lower()
        return host if host in self.app.allowed_hosts else None

    def mutation_checks(self, host: str) -> dict:
        """Token, Origin, Content-Type and size; returns the body, which must be a complete JSON object."""
        tokens = self.header_values("X-QR-Token")
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode(), self.app.token.encode()):
            raise ApiError(403, "missing or wrong X-QR-Token", code="invalid_page_token")
        origins = self.header_values("Origin")
        if len(origins) > 1 or (origins and origins[0] not in (f"http://{host}", f"https://{host}")):
            raise ApiError(403, "cross-origin request refused")
        if self.headers.get("Transfer-Encoding"):
            raise ApiError(411, "send a Content-Length, not a chunked body")
        lengths = self.header_values("Content-Length")
        if not lengths:
            raise ApiError(411, "send a Content-Length")
        if len(lengths) != 1 or not lengths[0].strip().isdigit():
            raise ApiError(400, "bad Content-Length")
        length = int(lengths[0].strip())
        if length > MAX_BODY:
            raise ApiError(413, f"body is larger than {MAX_BODY} bytes")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(415, "send Content-Type: application/json")
        raw = self.rfile.read(length) if length else b""
        if len(raw) != length:
            raise ApiError(400, "body is shorter than its Content-Length")
        if not raw.strip():
            raise ApiError(400, "send a JSON object body ({} when there is nothing to say)")
        try:
            body = loads(raw)
        except ParseError as e:
            raise ApiError(400, "body is not valid JSON") from e
        if not isinstance(body, dict):
            raise ApiError(400, "body must be a JSON object")
        return body

    def handle_request(self, method: str) -> None:
        try:
            if self.request_version == "HTTP/0.9":
                # Never legitimate here, and Python 3.13 skips header parsing for it. send() still upgrades the
                # reply to a full HTTP/1.0 response with the security headers.
                raise ApiError(400, "HTTP/0.9 requests are not supported")
            host = self.host()
            if host is None:
                raise ApiError(421, "Host not allowed")
            # Absolute-form targets (http://host/path) would carry a second authority beside Host; http.server
            # already turns a leading "//" into "/", so a target that is not a path is refused here.
            if not self.path.startswith("/"):
                raise ApiError(400, "request target must be a path (origin-form)")
            parts = urlsplit(self.path)
            path = parts.path
            if method not in ("GET", *MUTATIONS):
                raise ApiError(405, "method not allowed")
            if method == "GET" and not path.startswith("/api/"):
                found = self.app.static(path)
                if found is None:
                    raise ApiError(404, "not found")
                self.send(200, *found)
                return
            if not path.startswith("/api/"):
                raise ApiError(404, "not found")
            body = self.mutation_checks(host) if method in MUTATIONS else {}
            try:
                query = parse_qs(parts.query, keep_blank_values=True, strict_parsing=False, max_num_fields=50)
            except ValueError as e:
                raise ApiError(400, "bad query string") from e
            status, payload = self.app.route(method, path, query, body)
            self.send_json(status, payload)
        except ApiError as e:
            self.error(e.status, e.message, code=e.code)
        except Exception as e:  # never leak a traceback to the page
            self.error(500, f"internal error ({type(e).__name__})")
            if not self.app.quiet:
                raise


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, app: App, port: int):
        self.app = app
        super().__init__((BIND_HOST, port), Handler)
        bound = self.server_address[1]
        app.allowed_hosts = frozenset(
            {f"127.0.0.1:{bound}", f"localhost:{bound}", *(h.lower() for h in app.allowed_hosts)}
        )


def make_server(app: App, port: int, extra_hosts: tuple[str, ...] = ()) -> Server:
    """Bind 127.0.0.1:<port> (0 picks a free port); the allowed Hosts use the bound port."""
    app.allowed_hosts = frozenset(extra_hosts)
    return Server(app, port)
