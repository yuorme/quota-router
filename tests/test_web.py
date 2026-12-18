import contextlib
import fcntl
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from conftest import MAX_AGE, NOW, fixture_bytes
from quota_router import store
from quota_router._lock import lock_path
from quota_router.commands import Paths
from quota_router.free_resets import load_free_resets
from quota_router.model import Credits, ProviderReport, Status, Window
from quota_router.sensors import codex, gemini
from quota_router.sensors._proc import RunResult
from quota_router.web.server import CSP, MAX_BODY, App, Handler, make_server

EXAMPLES = Path(__file__).parent.parent / "examples"
TOKEN = "test-token-123"
TAILNET = "mac.tail1234.ts.net"


def claude_ok(cfg, now):
    windows = (
        Window("five_hour", 10, now + timedelta(hours=3), "file:test", now),
        Window("seven_day", 40, now + timedelta(days=4), "file:test", now),
    )
    return ProviderReport("claude", Status.OK, "file:test", observed_at=now, windows=windows)


def codex_live(cfg, now):
    return codex.parse_run(
        RunResult(0, fixture_bytes("codex", "live_stdout.jsonl"), b""), now=now, max_age_seconds=MAX_AGE
    )


def gemini_live(cfg, now):
    return gemini.parse_usage(fixture_bytes("gemini", "live.json"), now=now, max_age_seconds=MAX_AGE)


SENSORS = {"claude": claude_ok, "codex": codex_live, "gemini": gemini_live}


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class Client:
    def __init__(self, server, app):
        self.port = server.server_address[1]
        self.server = server
        self.app = app
        self.host = f"127.0.0.1:{self.port}"

    def request(
        self, method, path, body=None, *, token=TOKEN, host=None, headers=None, raw=None, ctype=None, bare=False
    ):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        if host is not False:
            conn.putheader("Host", self.host if host is None else host)
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        if data is None and method in ("POST", "PATCH", "DELETE") and not bare:
            data = b"{}"  # the page sends {} when there is nothing to say
        if token is not None and method != "GET":
            conn.putheader("X-QR-Token", token)
        if data is not None:
            if ctype != "":  # "" sends no Content-Type at all
                conn.putheader("Content-Type", "application/json" if ctype is None else ctype)
            conn.putheader("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        conn.endheaders()
        if data is not None:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                conn.send(data)
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        ctype_out = resp.getheader("Content-Type") or ""
        parsed = json.loads(payload) if ctype_out == "application/json" else payload
        return resp.status, resp, parsed

    def get(self, path, **kw):
        return self.request("GET", path, **kw)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    shutil.copy(EXAMPLES / ".quota-router.toml", tmp_path / ".quota-router.toml")
    config = tmp_path / "config.toml"
    config.write_text(
        "[providers.claude]\norchestrator = true\n"
        'orchestrator_floor = { window = "five_hour", reserve = 20 }\nmax_concurrent = 2\n'
        "[providers.codex]\nmax_concurrent = 5\n"
        f'[web]\nallowed_hosts = ["{TAILNET}"]\nproject = "{tmp_path / ".quota-router.toml"}"\n'
        '[prices."gpt-6.2-sol"]\nusd_per_mtok = 4.0\n'
    )
    static = tmp_path / "static"
    (static / "vendor").mkdir(parents=True)
    (static / "index.html").write_text(
        '<meta name="qr-token" content="{{QR_TOKEN}}"><script src="app.js"></script>'
    )
    (static / "app.js").write_text("console.log(1)")
    (static / "vendor" / "uPlot.min.css").write_text("x{}")
    (static / "notes.py").write_text("secret")
    (tmp_path / "secret.js").write_text("outside")
    return tmp_path


def start(env, **kw):
    clock = kw.pop("clock", Clock(NOW))
    app = App(
        config_path=env / "config.toml",
        token=TOKEN,
        sensors=SENSORS,
        clock=clock,
        paths=Paths(free_resets=env / "free-resets.toml", jobs=env / "jobs.jsonl"),
        db_path=env / "state" / "quota-router" / "quota.db",
        static_dir=env / "static",
        demo_dir=env / "demo",
        **kw,
    )
    server = make_server(app, 0, (TAILNET,))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return server, Client(server, app)


@pytest.fixture
def client(env):
    server, c = start(env)
    yield c
    server.shutdown()
    server.server_close()


# --- static files and headers ------------------------------------------------------------------------


def test_index_injects_token_with_security_headers(client):
    status, resp, body = client.get("/")
    assert status == 200
    assert f'<meta name="qr-token" content="{TOKEN}">'.encode() in body
    assert resp.getheader("Content-Type") == "text/html; charset=utf-8"
    assert resp.getheader("Content-Security-Policy") == CSP
    assert resp.getheader("X-Content-Type-Options") == "nosniff"
    assert resp.getheader("Cache-Control") == "no-store"
    assert resp.getheader("Access-Control-Allow-Origin") is None


def test_static_files(client):
    assert client.get("/app.js")[2] == b"console.log(1)"
    assert client.get("/static/app.js")[2] == b"console.log(1)"
    status, resp, _ = client.get("/vendor/uPlot.min.css")
    assert status == 200 and resp.getheader("Content-Type") == "text/css; charset=utf-8"
    for path in ("/notes.py", "/../secret.js", "/%2e%2e/secret.js", "/.hidden.js", "/missing.js", "/vendor/"):
        assert client.get(path)[0] == 404, path


# Each static-path guard on its own: every refused path below passes the other guards, so only the guard named
# in the test stands between the request and a real file.


def test_static_refuses_dot_dot_segments_even_inside_the_root(client):
    """The segment check refuses `..` outright, before any path is resolved: these stay inside the root."""
    assert client.get("/vendor/uPlot.min.css")[0] == 200
    for path in ("/vendor/../app.js", "/vendor/../vendor/uPlot.min.css", "/static/vendor/../app.js"):
        assert client.get(path)[0] == 404, path


def test_static_refuses_dotfiles(env, client):
    """Allowed extension, inside the root, a real file: only the leading dot refuses them."""
    static = env / "static"
    (static / ".hidden.js").write_text("dot")
    (static / ".config").mkdir()
    (static / ".config" / "app.json").write_text("{}")
    (static / "vendor" / ".env.txt").write_text("dot")
    (static / "visible.js").write_text("dot")
    assert client.get("/visible.js")[2] == b"dot"  # the same file without the dot is served
    for path in ("/.hidden.js", "/.config/app.json", "/vendor/.env.txt", "/static/.hidden.js"):
        assert client.get(path)[0] == 404, path


def test_static_refuses_extensions_off_the_allowlist(env, client):
    """Safe names, inside the root, real files: only the extension refuses them."""
    static = env / "static"
    for name in ("Makefile", "app.js.bak", "quota.db", "key.pem"):
        (static / name).write_text("x")
    assert client.get("/app.js")[0] == 200
    for path in ("/notes.py", "/Makefile", "/app.js.bak", "/quota.db", "/key.pem", "/static/notes.py"):
        assert client.get(path)[0] == 404, path


def test_static_refuses_paths_that_resolve_outside_the_root(env, client):
    """Safe segments and an allowed extension, but a symlink leads out of the root: only the containment check
    (after resolving) refuses them."""
    static = env / "static"
    (static / "link.js").symlink_to(env / "secret.js")
    (static / "outside").symlink_to(env, target_is_directory=True)
    (static / "alias.js").symlink_to(static / "app.js")
    assert client.get("/alias.js")[2] == b"console.log(1)"  # a link that stays inside is served
    for path in ("/link.js", "/outside/secret.js", "/static/link.js"):
        assert client.get(path)[0] == 404, path


def test_server_binds_loopback_only(client):
    """The socket is bound to 127.0.0.1 itself. The other tests can't tell: they connect to 127.0.0.1, which a
    0.0.0.0 (or "") bind would also accept."""
    sock = client.server.socket
    assert sock.family == socket.AF_INET
    assert sock.getsockname() == ("127.0.0.1", client.port)
    assert client.server.server_address == ("127.0.0.1", client.port)


def test_api_responses_have_security_headers(client):
    status, resp, _ = client.get("/api/status")
    assert status == 200
    assert resp.getheader("Content-Type") == "application/json"
    assert resp.getheader("Content-Security-Policy") == CSP
    assert resp.getheader("X-Content-Type-Options") == "nosniff"
    assert resp.getheader("Access-Control-Allow-Origin") is None


# --- security checks -----------------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1", "127.0.0.1:1", "localhost", "", False])
def test_wrong_host_is_refused(client, host):
    status, _, body = client.get("/api/status", host=host)
    assert status == 421 and body == {"error": "Host not allowed"}
    assert client.get("/", host=host)[0] == 421


def test_wrong_host_refuses_an_otherwise_valid_mutation(client):
    """Valid token and JSON body: only the Host is wrong, so this pins the Host check on mutations."""
    status, _, body = client.request("POST", "/api/refresh", {}, host="evil.example")
    assert status == 421 and body == {"error": "Host not allowed"}
    assert all(p["recorded_at"] is None for p in client.get("/api/status")[2]["providers"])  # no refresh ran
    assert client.request("POST", "/api/refresh", {})[0] == 200  # the same request with the right Host


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
def test_foreign_origin_is_refused_on_patch_and_delete(client, method):
    entry = {"repo": "o/r", "kind": "code", "provider": "codex", "model": "gpt-6.2-sol", "note": "keep"}
    e = client.request("POST", "/api/ledger", entry)[2]
    body = {"note": "changed"} if method == "PATCH" else {}
    status, _, refused = client.request(
        method, f"/api/ledger/{e['id']}", body, headers={"Origin": "https://evil.example"}
    )
    assert status == 403 and "cross-origin" in refused["error"]
    assert client.get(f"/api/ledger/{e['id']}")[2]["note"] == "keep"  # neither edited nor deleted
    same = {"Origin": f"http://{client.host}"}
    assert client.request(method, f"/api/ledger/{e['id']}", body, headers=same)[0] == 200


@pytest.mark.parametrize("second", ["{host}", "evil.example", TAILNET])
def test_duplicate_host_is_refused(client, second):
    """Two Host headers are refused whatever they say: neither the first nor the last is picked."""
    dup = {"Host": second.format(host=client.host)}  # sent after the client's own Host header
    for path in ("/api/status", "/"):
        status, resp, body = client.get(path, headers=dup)
        assert status == 421, path
        assert_security_headers(resp)
    assert body == {"error": "Host not allowed"}
    status, _, body = client.request("POST", "/api/refresh", {}, headers=dup)
    assert status == 421 and body == {"error": "Host not allowed"}
    assert all(p["recorded_at"] is None for p in client.get("/api/status")[2]["providers"])  # no refresh ran


@pytest.mark.parametrize("host", ["localhost:{port}", "127.0.0.1:{port}", TAILNET, TAILNET.upper()])
def test_allowed_hosts(client, host):
    assert client.get("/api/status", host=host.format(port=client.port))[0] == 200


@pytest.mark.parametrize("token", [None, "", "wrong", TOKEN + "x"])
def test_mutation_needs_token(client, token):
    status, resp, body = client.request("POST", "/api/refresh", {}, token=token)
    assert status == 403
    assert body == {"error": "missing or wrong X-QR-Token", "code": "invalid_page_token"}
    assert_security_headers(resp)
    assert all(p["recorded_at"] is None for p in client.get("/api/status")[2]["providers"])


def test_get_needs_no_token(client):
    assert client.get("/api/settings", token=None)[0] == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://localhost:1"])
def test_foreign_origin_is_refused(client, origin):
    status, _, body = client.request("POST", "/api/refresh", {}, headers={"Origin": origin})
    assert status == 403 and body == {"error": "cross-origin request refused"}


def test_same_origin_is_accepted(client):
    status, _, _ = client.request("POST", "/api/refresh", {}, headers={"Origin": f"http://{client.host}"})
    assert status == 200
    status, _, _ = client.request("POST", "/api/refresh", host=TAILNET, headers={"Origin": f"https://{TAILNET}"})
    assert status == 200


@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data"])
def test_non_json_body_is_415(client, ctype):
    status, _, _ = client.request("POST", "/api/ledger", raw=b'{"repo": "x"}', ctype=ctype)
    assert status == 415


def test_oversize_body_is_413(client):
    status, _, body = client.request("POST", "/api/ledger", raw=b" " * (MAX_BODY + 1))
    assert status == 413 and "larger" in body["error"]


def test_body_at_limit_is_read(client):
    pad = MAX_BODY - len(b'{"note": ""}')
    status, _, body = client.request("POST", "/api/free-resets/use", raw=b'{"note": "' + b"a" * pad + b'"}')
    assert status == 400 and "unknown field" in body["error"]


def test_invalid_json_is_400(client):
    status, _, body = client.request("POST", "/api/ledger", raw=b"{nope")
    assert status == 400 and body["error"] == "body is not valid JSON"
    status, _, body = client.request("POST", "/api/ledger", raw=b'{"a": 1, "a": 2}')
    assert status == 400


@pytest.mark.parametrize("method", ["PUT", "OPTIONS"])
def test_other_methods_are_405(client, method):
    status, resp, _ = client.request(method, "/api/status")
    assert status == 405
    assert_security_headers(resp)


def test_unknown_api_path_and_wrong_method(client):
    assert client.get("/api/nope")[0] == 404
    assert client.request("DELETE", "/api/status")[0] == 405
    assert client.request("POST", "/api/status", {})[0] == 405


# --- status and refresh --------------------------------------------------------------------------------


def test_status_before_any_record(client):
    status, _, doc = client.get("/api/status")
    assert status == 200 and doc["schema_version"] == 1 and doc["now"] == "2026-12-10T19:03:24Z"
    assert [p["provider"] for p in doc["providers"]] == ["claude", "codex", "gemini"]
    assert all(p["status"] == "unknown" and p["recorded_at"] is None for p in doc["providers"])
    assert {p["decision"] for p in doc["plans"]} == {"hold"}


def test_status_ages_credits_only_from_observation_time(client):
    report = ProviderReport("codex", Status.OK, "s", observed_at=NOW, credits=Credits(True, False, "5"))
    with store.opened(client.app.db_path) as conn:
        store.record(conn, [report], NOW + timedelta(seconds=10))

    client.app.clock.now = NOW + timedelta(seconds=MAX_AGE)
    assert by_name(client.get("/api/status")[2], "codex")["status"] == "ok"
    client.app.clock.now += timedelta(seconds=1)
    stale = by_name(client.get("/api/status")[2], "codex")
    assert stale["status"] == "stale"
    assert stale["credits"]["balance"] == "5"


def test_status_can_serialize_recorded_float_window_minutes(client):
    with store.opened(client.app.db_path) as conn:
        store.record(conn, [claude_ok(None, NOW)], NOW)
        with store.transaction(conn):
            conn.execute(
                "UPDATE snapshots SET report_json = json_set(report_json, '$.windows[0].window_minutes', 300.0)"
            )
    assert client.get("/api/status")[0] == 200


def test_refresh_records_and_status_reads_the_store(env, client):
    status, _, doc = client.request("POST", "/api/refresh")
    assert status == 200
    assert [p["status"] for p in doc["providers"]] == ["ok", "ok", "ok"]
    status, _, doc = client.get("/api/status")
    by = {p["provider"]: p for p in doc["providers"]}
    assert by["claude"]["status"] == "ok" and by["claude"]["recorded_at"] == "2026-12-10T19:03:24Z"
    assert by["codex"]["credits"]["balance"] is not None
    roles = {p["role"]: p for p in doc["plans"]}
    assert set(roles) >= {"coder", "reviewer"}
    assert all(
        set(p) == {"project", "role", "decision", "provider", "model", "effort", "wait_until", "reasons"}
        for p in doc["plans"]
    )
    # An hour later, the recorded readings are stale: /api/status never reports an old reading as ok.
    client.app.clock.now = NOW + timedelta(hours=1)
    _, _, doc = client.get("/api/status")
    assert {p["status"] for p in doc["providers"]} == {"stale"}


def test_status_resolves_default_fixed_and_overridden_stops_on_each_read(env, client):
    path = env / "config.toml"
    section = "[providers.claude]"
    path.write_text(path.read_text().replace(section, section + "\nstop_at = { seven_day = 35 }"))
    status, _, fresh = client.request("POST", "/api/refresh")
    assert status == 200
    for provider in fresh["providers"]:
        assert provider["allow_credits"] is False
        for w in provider["windows"]:
            expected = 95 if w["name"] == "five_hour" else 99
            if provider["provider"] == "claude" and w["name"] == "seven_day":
                expected = 35
            assert w["stop_at"] == expected
            assert w["stop_at_reached"] is (w["used_percent"] >= expected)
            assert "stop_at_schedule" not in w

    # Reuse the same 40% reading while changing only the policy.
    key = "providers.claude.stop_at.seven_day"
    for value, limit, blocked in [(45, 45, False), (40.0000000005, 40.0000000005, True), (None, 35, True)]:
        assert client.request("PATCH", "/api/settings", {"key": key, "value": value})[0] == 200
        report = by_name(client.get("/api/status")[2], "claude")
        week = next(w for w in report["windows"] if w["name"] == "seven_day")
        assert week["stop_at"] == limit and week["stop_at_reached"] is blocked
    change = {"key": "providers.codex.allow_credits", "value": True}
    assert client.request("PATCH", "/api/settings", change)[0] == 200
    assert by_name(client.get("/api/status")[2], "codex")["allow_credits"] is True


def test_refresh_keeps_sub_second_order_against_a_cli_record(env, client, monkeypatch):
    """A `record` batch at .100000Z, then a web refresh at .800000Z in the same second: the refresh is the newer
    reading, so it's what /api/status shows next. The web clock keeps full precision; output rounds."""
    from quota_router.web import server as web_server

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return (NOW + timedelta(milliseconds=800)).astimezone(tz)

    cli_at = NOW + timedelta(milliseconds=100)
    old = Window("weekly", 30.0, NOW + timedelta(days=2), "file:test", cli_at, group="codex")
    with store.opened(env / "state" / "quota-router" / "quota.db") as conn:
        cli_batch = [ProviderReport("codex", Status.OK, "file:test", observed_at=cli_at, windows=(old,))]
        store.record(conn, cli_batch, cli_at)
    assert [w["used_percent"] for w in by_name(client.get("/api/status")[2], "codex")["windows"]] == [30.0]

    monkeypatch.setattr(web_server, "datetime", Later)
    client.app.clock = web_server._now  # the server's real clock
    status, _, fresh = client.request("POST", "/api/refresh")
    assert status == 200
    refreshed = [w["used_percent"] for w in by_name(fresh, "codex")["windows"]]
    assert refreshed and 30.0 not in refreshed
    _, _, doc = client.get("/api/status")
    assert [w["used_percent"] for w in by_name(doc, "codex")["windows"]] == refreshed
    with store.opened(env / "state" / "quota-router" / "quota.db") as conn:
        stored = conn.execute("SELECT recorded_at FROM snapshots WHERE provider = 'codex' ORDER BY id").fetchall()
        # The refresh's readings are observed at the clock's full-precision time, in both tables.
        snap = conn.execute("SELECT observed_at FROM snapshots WHERE recorded_at LIKE '%.800000Z'").fetchall()
        windows = conn.execute(
            "SELECT s.provider, w.name, w.observed_at FROM snapshot_windows w"
            " JOIN snapshots s ON s.id = w.snapshot_id WHERE s.recorded_at LIKE '%.800000Z'"
        ).fetchall()
    assert [r[0] for r in stored] == ["2026-12-10T19:03:24.100000Z", "2026-12-10T19:03:24.800000Z"]
    assert snap and {r[0] for r in snap} == {"2026-12-10T19:03:24.800000Z"}
    # Every provider's windows, Claude's included, keep the full-precision time.
    claude = sorted((name, at) for provider, name, at in windows if provider == "claude")
    assert claude == [("five_hour", "2026-12-10T19:03:24.800000Z"), ("seven_day", "2026-12-10T19:03:24.800000Z")]
    assert {r[0] for r in windows} == {"claude", "codex", "gemini"}
    assert {r[2] for r in windows} == {"2026-12-10T19:03:24.800000Z"}
    # Round only for display.
    assert doc["now"] == fresh["now"] == "2026-12-10T19:03:24Z"
    assert by_name(doc, "codex")["recorded_at"] == "2026-12-10T19:03:24Z"


def by_name(doc, provider):
    return next(p for p in doc["providers"] if p["provider"] == provider)


def test_refresh_takes_no_body(client):
    assert client.request("POST", "/api/refresh", {"x": 1})[0] == 400


def test_status_can_wait_for_a_busy_refresh_without_starting_another(client, monkeypatch):
    waiting_started = threading.Event()
    started = threading.Event()
    release = threading.Event()
    reads = []

    def slow_sensor(cfg, now):
        reads.append(now)
        started.set()
        assert release.wait(timeout=5)
        return claude_ok(cfg, now)

    client.app.sensors = {**SENSORS, "claude": slow_sensor}
    with ThreadPoolExecutor(max_workers=2) as pool:
        refresh = pool.submit(client.request, "POST", "/api/refresh")
        try:
            assert started.wait(timeout=5)
            status, resp, body = client.request("POST", "/api/refresh")
            assert status == 429 and body == {"error": "a refresh is already running"}
            assert_security_headers(resp)

            done = client.app.refresh_done
            wait = done.wait

            def observed_wait():
                waiting_started.set()
                assert wait(timeout=5)

            monkeypatch.setattr(done, "wait", observed_wait)
            waiting = pool.submit(client.get, "/api/status?after_refresh=1")
            assert waiting_started.wait(timeout=5)
            assert not client.app.refresh_lock.locked()
            assert by_name(client.get("/api/status")[2], "claude")["recorded_at"] is None
            assert not waiting.done()
        finally:
            release.set()
        assert refresh.result()[0] == 200
        status, _, doc = waiting.result()
    assert status == 200 and by_name(doc, "claude")["status"] == "ok"
    assert reads == [NOW]


def test_project_error_is_reported_not_raised(env, client):
    (env / ".quota-router.toml").write_text("[roles.x]\ncandidates = []\n")
    status, _, doc = client.get("/api/status")
    assert status == 200 and doc["plans"] == [] and "candidates" in doc["plans_error"]


def test_role_pace_reads_the_app_database_once_per_request(env, client, monkeypatch):
    """The page's database (`App.db_path`) is not beside the jobs file; pace must read it, once for all roles."""
    from quota_router import pace

    assert client.app.db_path.parent != client.app.paths.jobs.parent
    roles = (
        "candidates = [\n"
        '  { provider = "claude", model = "opus", effort = "high" },\n'
        '  { provider = "codex", model = "sol", effort = "high", group = "codex" },\n]\n'
    )
    (env / ".quota-router.toml").write_text(f"[roles.a]\n{roles}[roles.b]\n{roles}")
    with store.opened(client.app.db_path) as conn:
        # Codex: 10% at a steady rate 24 h into its week, resets in 144 h -> 70% projected vs 99: cold.
        for i in range(13):
            at = NOW - timedelta(hours=24 - 2 * i)
            w = Window("weekly", 10 * i / 12, NOW + timedelta(hours=144), "file:test", at, group="codex")
            rep = ProviderReport(
                "codex",
                Status.OK,
                "file:test",
                observed_at=at,
                windows=(w,),
                details={"ordinary_usage_allowed": True},
            )
            store.record(conn, [rep], at)
        store.record(conn, [claude_ok(None, NOW)], NOW)  # Claude is more urgent but has no pace
    reads = []
    real = pace.read_points
    monkeypatch.setattr(pace, "read_points", lambda path, now: reads.append(path) or real(path, now))
    _, _, doc = client.get("/api/status")
    assert reads == [client.app.db_path]
    assert [(p["role"], p["model"]) for p in doc["plans"]] == [("a", "sol"), ("b", "sol")]
    assert any(r.startswith("pace cold") for r in doc["plans"][0]["reasons"])
    with (env / "config.toml").open("a") as f:
        f.write("[pace]\nenabled = false\n")
    _, _, doc = client.get("/api/status")
    assert [(p["role"], p["model"]) for p in doc["plans"]] == [("a", "opus"), ("b", "opus")]


def test_config_error_is_500_json(env, client):
    (env / "config.toml").write_text("nope = 1\n")
    status, _, doc = client.get("/api/settings")
    assert status == 500 and doc["error"].startswith("config error")


# --- history and resets --------------------------------------------------------------------------------


def test_history(env, client):
    reset1, reset2 = NOW - timedelta(hours=2), NOW + timedelta(hours=3)
    with store.opened(client.app.db_path) as conn:
        for i in range(30):  # 10-minute readings over the last five hours, with a reset two hours ago
            at = NOW - timedelta(minutes=290 - 10 * i)
            before = at < reset1
            used = 50 + i if before else (i - 17) * 2.0
            w = Window("five_hour", used, reset1 if before else reset2, "s", at)
            credits_ = None
            store.record(conn, [ProviderReport("claude", Status.OK, "s", observed_at=at, windows=(w,))], at)
        from quota_router.model import Credits

        for i, balance in enumerate(["100.5", "90.25"]):
            at = NOW - timedelta(minutes=30 - 10 * i)
            w = Window("weekly", 100, NOW + timedelta(days=2), "s", at, group="codex")
            store.record(
                conn,
                [
                    ProviderReport(
                        "codex",
                        Status.OK,
                        "s",
                        observed_at=at,
                        windows=(w,),
                        credits=Credits(True, False, balance),
                    )
                ],
                at,
            )
        assert credits_ is None
    status, _, doc = client.get("/api/history?range=5h")
    assert status == 200 and doc["now"] == "2026-12-10T19:03:24Z" and doc["range"] == "5h"
    by = {(s["provider"], s["window"]): s for s in doc["series"]}
    claude = by[("claude", "five_hour")]
    assert len(claude["points"]) == 30
    assert claude["resets"] == ["2026-12-10T17:03:24Z"]
    assert claude["current_reset"] == "2026-12-10T22:03:24Z"
    proj = claude["projection"]
    assert proj["to"][0] == "2026-12-10T22:03:24Z" and 0 <= proj["to"][1] <= 100 and proj["basis_hours"] > 0.5
    assert by[("codex", "weekly")]["group"] == "codex" and by[("codex", "weekly")]["projection"] is None
    assert doc["credits"] == [
        {"provider": "codex", "points": [["2026-12-10T18:33:24Z", 100.5], ["2026-12-10T18:43:24Z", 90.25]]}
    ]
    for rng in ("24h", "7d", "30d"):
        assert client.get(f"/api/history?range={rng}")[0] == 200
    assert client.get("/api/history?range=1y")[0] == 400
    assert client.get("/api/history?range=5h&range=7d")[0] == 400


def test_idle_gemini_five_hour_without_reset_is_served_everywhere(env, client):  # issue #15
    raw = fixture_bytes("gemini", "idle_five_hour_no_reset.json")
    client.app.sensors = {
        **SENSORS,
        "gemini": lambda cfg, now: gemini.parse_usage(raw, now=now, max_age_seconds=MAX_AGE),
    }
    status, _, doc = client.request("POST", "/api/refresh")
    assert status == 200 and by_name(doc, "gemini")["status"] == "ok"
    # /api/status re-finalizes the recorded report: still ok, with resets_at null.
    _, _, doc = client.get("/api/status")
    gem = by_name(doc, "gemini")
    assert gem["status"] == "ok"
    five = next(w for w in gem["windows"] if w["group"] == "Gemini Models" and w["name"] == "five_hour")
    assert five["resets_at"] is None
    # /api/history serves the window (a point with no reset, no current_reset).
    _, _, hist = client.get("/api/history?range=24h")
    series = next(
        s
        for s in hist["series"]
        if (s["provider"], s["group"], s["window"]) == ("gemini", "Gemini Models", "five_hour")
    )
    assert len(series["points"]) == 1 and series["current_reset"] is None
    # /api/resets lists it after the dated windows.
    _, _, resets = client.get("/api/resets")
    gemini_five = [w for w in resets["windows"] if w["provider"] == "gemini" and w["window"] == "five_hour"]
    assert gemini_five and all(w["resets_at"] is None for w in gemini_five)
    assert resets["windows"][-1]["resets_at"] is None


def test_resets_and_free_resets(env, client):
    client.request("POST", "/api/refresh")
    status, _, entry = client.request(
        "POST", "/api/free-resets", {"provider": "claude", "expires_at": "2026-12-15T00:00:00Z", "note": "promo"}
    )
    assert status == 200
    assert (
        entry["provider"] == "claude"
        and entry["expires_at"] == "2026-12-15T00:00:00Z"
        and entry["note"] == "promo"
    )
    assert entry["expired"] is False and len(entry["id"]) == 12
    status, _, doc = client.get("/api/resets")
    times = [w["resets_at"] for w in doc["windows"] if w["resets_at"]]
    assert times == sorted(times) and len(doc["windows"]) >= 4
    assert set(doc["windows"][0]) == {"provider", "group", "window", "used_percent", "resets_at"}
    assert doc["free_resets"] == [entry]
    for bad in (
        {"provider": "x", "expires_at": "2026-12-15T00:00:00Z"},
        {"provider": "claude", "expires_at": "2026-12-15T00:00:00"},
        {"provider": "claude", "expires_at": "2026-01-01T00:00:00Z"},
        {"provider": "claude"},
        {"provider": "claude", "expires_at": 5},
        {"provider": "claude", "expires_at": "2026-12-15T00:00:00Z", "extra": 1},
    ):
        assert client.request("POST", "/api/free-resets", bad)[0] == 400, bad
    status, _, used = client.request("POST", "/api/free-resets/use", {"provider": "claude"})
    assert status == 200 and used == entry
    assert client.request("POST", "/api/free-resets/use", {"provider": "claude"})[0] == 400
    _, _, audit = client.get("/api/audit")
    assert [a["action"] for a in audit["entries"]] == ["free_resets.use", "free_resets.add"]
    assert audit["entries"][0]["actor"] == "web"
    # One target form for CLI and web: the provider, not the entry's id (test_cli_free_resets_are_audited).
    assert [a["target"] for a in audit["entries"]] == ["free_resets/claude", "free_resets/claude"]


# --- settings and audit --------------------------------------------------------------------------------


def test_settings(env, client):
    status, _, doc = client.get("/api/settings")
    assert status == 200 and doc["overrides_path"] == str(env / "overrides.json")
    by = {s["key"]: s for s in doc["settings"]}
    assert by["providers.codex.max_concurrent"] == {
        "key": "providers.codex.max_concurrent",
        "value": 5,
        "source": "config",
        "type": "int",
    }
    assert by["providers.claude.orchestrator_floor.reserve"]["value"] == 20
    status, _, s = client.request(
        "PATCH", "/api/settings", {"key": "providers.codex.allow_credits", "value": True}
    )
    assert status == 200 and s == {
        "key": "providers.codex.allow_credits",
        "value": True,
        "source": "override",
        "type": "bool",
    }
    assert json.loads((env / "overrides.json").read_text())["values"] == {"providers.codex.allow_credits": True}
    for bad in (
        {"key": "providers.codex.allow_credits", "value": "yes"},
        {"key": "providers.claude.stop_at.five_hour", "value": 0},
        {"key": "providers.claude.orchestrator_floor.reserve", "value": 100},
        {"key": "providers.codex.max_concurrent", "value": 0},
        {"key": "web.port", "value": 1},
        {"key": "providers.codex.allow_credits"},
        {"key": 5, "value": 1},
    ):
        assert client.request("PATCH", "/api/settings", bad)[0] == 400, bad
    status, _, s = client.request(
        "PATCH", "/api/settings", {"key": "providers.codex.allow_credits", "value": None}
    )
    assert s["source"] == "default" and s["value"] is False
    _, _, audit = client.get("/api/audit?limit=5")
    entries = audit["entries"]
    assert [e["action"] for e in entries] == ["settings.clear", "settings.set"]
    assert entries[1]["target"] == "providers.codex.allow_credits"
    assert json.loads(entries[1]["old_json"]) == {"value": False, "source": "default"}
    assert json.loads(entries[1]["new_json"]) == {"value": True, "source": "override"}
    assert client.get("/api/audit?limit=0")[0] == 400
    assert client.get("/api/audit?limit=x")[0] == 400


# --- ledger --------------------------------------------------------------------------------------------


def test_ledger_endpoints(client):
    body = {"repo": "o/r", "pr": 3, "kind": "code", "provider": "codex", "model": "gpt-6.2-sol", "tokens": 250000}
    status, resp, e = client.request("POST", "/api/ledger", body)
    assert status == 201 and e["usd_estimate"] == 1.0 and e["quota_delta"] is None
    assert_security_headers(resp)  # the created response carries them too (CSP, nosniff, no-store, DENY)
    review = {**body, "kind": "review", "tokens": 500000, "blockers": 1, "verdict": "request_changes"}
    client.request("POST", "/api/ledger", review)
    assert client.request("POST", "/api/ledger", {**body, "kind": "nap"})[0] == 400
    for zero in ({"pr": 0}, {"issue": 0}):  # the form's min is 1 too
        assert client.request("POST", "/api/ledger", {**body, **zero})[0] == 400
    status, _, doc = client.get("/api/ledger?repo=o/r&pr=3")
    assert status == 200 and [x["kind"] for x in doc["entries"]] == ["review", "code"]
    assert client.get("/api/ledger?pr=x")[0] == 400
    status, _, e2 = client.request("PATCH", f"/api/ledger/{e['id']}", {"tokens": 500000})
    assert status == 200 and e2["usd_estimate"] == 2.0
    assert client.get(f"/api/ledger/{e['id']}")[2]["tokens"] == 500000
    assert client.request("PATCH", f"/api/ledger/{e['id']}", {"verdict": "meh"})[0] == 400
    assert client.request("PATCH", "/api/ledger/999", {"note": "x"})[0] == 404
    _, _, roll = client.get("/api/ledger/rollup?repo=o/r")
    p3 = roll["prs"][0]
    assert (p3["usd_estimate"], p3["coder_usd"], p3["review_usd"], p3["usd_per_blocker"]) == (4.0, 2.0, 2.0, 2.0)
    assert client.request("DELETE", f"/api/ledger/{e['id']}", {})[0] == 200  # the page sends {}
    assert client.request("DELETE", f"/api/ledger/{e['id']}")[0] == 404
    assert [x["kind"] for x in client.get("/api/ledger")[2]["entries"]] == ["review"]
    assert client.request("PUT", f"/api/ledger/{e['id']}")[0] == 405


def test_ledger_entry_ending_at_the_top_of_the_time_range(client):
    body = {"repo": "o/r", "kind": "code", "provider": "codex", "model": "m", "ended_at": "9999-12-31T23:59:59Z"}
    status, _, e = client.request("POST", "/api/ledger", {**body, "started_at": "2026-12-10T12:00:00Z"})
    assert status == 201 and e["quota_delta"] is None
    status, _, doc = client.get("/api/ledger")
    assert status == 200 and [x["id"] for x in doc["entries"]] == [e["id"]]
    assert client.get(f"/api/ledger/{e['id']}")[0] == 200


def test_history_hides_the_projection_when_the_latest_report_has_no_windows(env, client):
    with store.opened(client.app.db_path) as conn:
        for i in range(4):
            at = NOW - timedelta(minutes=60 - 10 * i)
            w = Window("five_hour", 10 + i, NOW + timedelta(hours=3), "s", at, group="codex")
            store.record(conn, [ProviderReport("codex", Status.OK, "s", observed_at=at, windows=(w,))], at)

        def projection():
            (s,) = [s for s in client.get("/api/history?range=5h")[2]["series"] if s["provider"] == "codex"]
            return s["projection"]

        assert projection() is not None
        # A valid credits-only report (no windows) is now the latest: the five-hour window has vanished.
        at = NOW - timedelta(minutes=5)
        report = ProviderReport("codex", Status.OK, "s", observed_at=at, credits=Credits(True, False, "3"))
        store.record(conn, [report], at)
        assert projection() is None


def test_history_reads_one_snapshot(env, client, monkeypatch):
    """A record batch committed between /api/history's queries is not half-seen."""
    with store.opened(client.app.db_path) as conn:
        for i in range(4):
            at = NOW - timedelta(minutes=60 - 10 * i)
            w = Window("five_hour", 10 + i, NOW + timedelta(hours=3), "s", at, group="codex")
            store.record(conn, [ProviderReport("codex", Status.OK, "s", observed_at=at, windows=(w,))], at)
    real_credit_points = store.credit_points
    committed = []

    def credit_points_then_commit(conn, since, until):
        out = real_credit_points(conn, since, until)
        if not committed:  # once: a credits-only batch lands after the points were read
            at = NOW - timedelta(minutes=5)
            report = ProviderReport("codex", Status.OK, "s", observed_at=at, credits=Credits(True, False, "3"))
            with store.opened(client.app.db_path) as other:
                store.record(other, [report], at)
            committed.append(at)
        return out

    monkeypatch.setattr(store, "credit_points", credit_points_then_commit)
    status, _, doc = client.get("/api/history?range=5h")
    assert status == 200 and committed
    # Points, credits and membership all predate the batch: the five-hour window is still the latest's.
    (s,) = [s for s in doc["series"] if s["provider"] == "codex"]
    assert s["projection"] is not None and doc["credits"] == []
    # The next read sees the batch.
    (s,) = [s for s in client.get("/api/history?range=5h")[2]["series"] if s["provider"] == "codex"]
    assert s["projection"] is None


def test_delete_needs_token(client):
    assert client.request("DELETE", "/api/ledger/1", token=None)[0] == 403


# --- demo mode -----------------------------------------------------------------------------------------


@pytest.fixture
def demo(env):
    d = env / "demo"
    d.mkdir()
    (d / "status.json").write_text('{"demo": "status"}')
    (d / "history.json").write_text('{"demo": "history"}')
    (d / "history_5h.json").write_text('{"demo": "history 5h"}')
    (d / "ledger_rollup.json").write_text('{"demo": "rollup"}')
    (d / "broken.json").write_text("{")
    server, c = start(env, demo=True)
    yield c
    server.shutdown()
    server.server_close()


def test_demo_mode(env, demo):
    assert demo.get("/api/status")[2] == {"demo": "status"}
    assert demo.get("/api/history?range=5h")[2] == {"demo": "history 5h"}
    assert demo.get("/api/history?range=7d")[2] == {"demo": "history"}
    assert demo.get("/api/ledger/rollup")[2] == {"demo": "rollup"}
    assert demo.get("/api/settings")[0] == 404
    assert demo.get("/api/broken")[0] == 500
    status, _, echo = demo.request("POST", "/api/ledger", {"repo": "x"})
    assert status == 200 and echo == {"repo": "x"}
    assert demo.request("PATCH", "/api/settings", {"key": "claude.probe", "value": True})[0] == 200
    assert not (env / "overrides.json").exists()
    assert not (env / "state" / "quota-router" / "quota.db").exists()
    # The security checks still apply in demo mode.
    assert demo.request("POST", "/api/ledger", {"repo": "x"}, token=None)[0] == 403
    assert demo.get("/api/status", host="evil.example")[0] == 421


def test_package_ships_demo_and_static_dirs():
    from quota_router.web import server

    assert server.STATIC_DIR.name == "static" and server.DEMO_DIR.name == "demo"
    assert server.STATIC_DIR.parent == Path(server.__file__).parent


def test_packaged_page_and_demo_fixtures(env):
    """The shipped index.html gets the token, every page asset it references is served, and every GET endpoint
    has a demo fixture."""
    from quota_router.web import server as web_server

    server, c = start(env, demo=True)
    c.app.static_dir = web_server.STATIC_DIR
    c.app.demo_dir = web_server.DEMO_DIR
    try:
        status, _, page = c.get("/")
        assert status == 200 and f'content="{TOKEN}"'.encode() in page and b"{{QR_TOKEN}}" not in page
        for ref in re.findall(rb'(?:src|href)="([^"#:]+)"', page):
            assert c.get("/" + ref.decode().lstrip("./"))[0] == 200, ref
        status, resp, _ = c.get("/js/main.js")
        assert status == 200 and resp.getheader("Content-Type").startswith("text/javascript")
        for path in (
            "/api/status",
            "/api/resets",
            "/api/settings",
            "/api/audit",
            "/api/ledger",
            "/api/ledger/rollup",
        ):
            assert c.get(path)[0] == 200, path
        for rng in ("5h", "24h", "7d", "30d"):
            assert c.get(f"/api/history?range={rng}")[0] == 200
    finally:
        server.shutdown()
        server.server_close()


# --- review round 1 -----------------------------------------------------------------------------------


def test_settings_audit_comes_from_the_locked_update(env, client, monkeypatch):
    """Another tab's change that lands after this request read the config but before it took the lock is this
    update's `old`, not the stale value read earlier."""
    from quota_router.config import load_layers
    from quota_router.overrides import set_override as real_set_override
    from quota_router.web import server as web_server

    def other_tab_first(path, raw, key, value, parse, then=None):
        real_set_override(path, load_layers(env / "config.toml").raw, key, True, parse)  # tab 2, completed
        return real_set_override(path, raw, key, value, parse, then=then)

    monkeypatch.setattr(web_server, "set_override", other_tab_first)
    status, _, s = client.request(
        "PATCH", "/api/settings", {"key": "providers.codex.allow_credits", "value": False}
    )
    assert status == 200 and s["value"] is False and s["source"] == "override" and "audit_error" not in s
    (entry,) = client.get("/api/audit")[2]["entries"]
    assert json.loads(entry["old_json"]) == {"value": True, "source": "override"}  # tab 2's value
    assert json.loads(entry["new_json"]) == {"value": False, "source": "override"}


def test_audit_failure_keeps_the_saved_change(env, client):
    def broken(*args):
        raise sqlite3.OperationalError("disk I/O error")

    client.app.audit = broken
    status, _, s = client.request(
        "PATCH", "/api/settings", {"key": "providers.codex.allow_credits", "value": True}
    )
    assert status == 200 and s["value"] is True and "audit entry was not written" in s["audit_error"]
    assert json.loads((env / "overrides.json").read_text())["values"] == {"providers.codex.allow_credits": True}
    body = {"provider": "claude", "expires_at": "2026-12-15T00:00:00Z"}
    status, _, fr = client.request("POST", "/api/free-resets", body)
    assert status == 200 and fr["audit_error"] and fr["provider"] == "claude"
    assert len(load_free_resets(env / "free-resets.toml")) == 1  # saved once; nothing to retry
    status, _, used = client.request("POST", "/api/free-resets/use", {"provider": "claude"})
    assert status == 200 and used["audit_error"] and used["expires_at"] == "2026-12-15T00:00:00Z"
    assert load_free_resets(env / "free-resets.toml") == []


def test_successful_changes_have_no_audit_error(client):
    _, _, s = client.request("PATCH", "/api/settings", {"key": "claude.probe", "value": True})
    _, _, fr = client.request(
        "POST", "/api/free-resets", {"provider": "codex", "expires_at": "2026-12-15T00:00:00Z"}
    )
    _, _, used = client.request("POST", "/api/free-resets/use", {"provider": "codex"})
    assert "audit_error" not in s and "audit_error" not in fr and "audit_error" not in used
    assert [e["action"] for e in client.get("/api/audit")[2]["entries"]] == [
        "free_resets.use",
        "free_resets.add",
        "settings.set",
    ]


def lock_is_held(path: Path) -> bool:
    """Whether someone holds `<path>.lock`. A second open file description can't take an flock that is held, even
    in the same process."""
    fd = os.open(lock_path(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def test_audit_rows_are_written_under_the_file_lock(env, client):
    """Each audit row is written while the file's lock is still held, so audit rows follow the writes' order."""
    overrides, resets = env / "overrides.json", env / "free-resets.toml"
    real_audit, seen = client.app.audit, []

    def probing_audit(action, target, old, new):
        seen.append((action, lock_is_held(overrides if action.startswith("settings") else resets)))
        real_audit(action, target, old, new)

    client.app.audit = probing_audit
    assert client.request("PATCH", "/api/settings", {"key": "claude.probe", "value": True})[0] == 200
    body = {"provider": "codex", "expires_at": "2026-12-15T00:00:00Z"}
    assert client.request("POST", "/api/free-resets", body)[0] == 200
    assert client.request("POST", "/api/free-resets/use", {"provider": "codex"})[0] == 200
    assert seen == [("settings.set", True), ("free_resets.add", True), ("free_resets.use", True)]
    # The probe tells the difference: once the requests are done, neither lock is held.
    assert not lock_is_held(overrides) and not lock_is_held(resets)


# Literal expectations, independent of the server's CSP constant.
CSP_DIRECTIVES = (
    "default-src 'self'",
    "style-src 'self'",
    "script-src 'self'",
    "img-src 'self' data:",
    "frame-ancestors 'none'",
)


def assert_security_headers(resp):
    csp = resp.getheader("Content-Security-Policy") or ""
    directives = {d.strip() for d in csp.split(";")}
    assert set(CSP_DIRECTIVES) <= directives, csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp and "*" not in csp
    assert resp.getheader("X-Content-Type-Options") == "nosniff"
    assert resp.getheader("Cache-Control") == "no-store"
    assert resp.getheader("X-Frame-Options") == "DENY"
    assert resp.getheader("Access-Control-Allow-Origin") is None


def test_csp_directives_on_success_and_error(client):
    for path, code in (("/", 200), ("/api/status", 200), ("/api/nope", 404)):
        status, resp, _ = client.get(path)
        assert status == code
        assert_security_headers(resp)
    status, resp, _ = client.get("/api/status", host="evil.example")
    assert status == 421
    assert_security_headers(resp)


def raw_request(client, data: bytes):
    """Send bytes as-is and parse the reply with http.client (for http.server's own error paths)."""
    sock = socket.create_connection(("127.0.0.1", client.port), timeout=10)
    sock.sendall(data)
    sock.shutdown(socket.SHUT_WR)  # nothing more is coming, so a short body ends here
    resp = http.client.HTTPResponse(sock)
    resp.begin()
    body = resp.read()
    sock.close()
    return resp, body


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"BREW /api/status HTTP/1.1\r\nHost: {host}\r\n\r\n", 501),  # unknown method
        (b"GET /api/status HTTP/1.1 extra\r\nHost: {host}\r\n\r\n", 400),  # bad request line
        (b"GET /api/status HTTP/x\r\nHost: {host}\r\n\r\n", 400),  # bad version
        (b"GET /api/nope\r\nHost: {host}\r\n\r\n", 400),  # HTTP/0.9 request line, refused on every Python
        (b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\nHost: {host}\r\n\r\n", 414),  # request line too long
        (b"GET / HTTP/1.1\r\nHost: {host}\r\nX: " + b"a" * 70000 + b"\r\n\r\n", 431),  # header too long
    ],
)
def test_inherited_error_paths_carry_security_headers(client, data, code):
    resp, body = raw_request(client, data.replace(b"{host}", client.host.encode()))
    assert resp.status == code
    assert resp.getheader("Content-Type") == "application/json" and "error" in json.loads(body)
    assert_security_headers(resp)


def test_headers_without_get_all_read_as_no_host(client):
    """Python 3.13 sets `headers = {}` for HTTP/0.9 request lines; that must give 421, never a 500."""
    handler = Handler.__new__(Handler)  # no socket: drive the checks directly
    handler.server = client.server
    handler.headers = {}
    handler.request_version = "HTTP/1.0"
    handler.command = "GET"
    handler.path = "/api/status"
    errors = []
    handler.error = lambda status, message, *, code: errors.append((status, message, code))
    assert handler.header_values("Host") == []
    assert handler.host() is None
    handler.handle_request("GET")
    assert errors == [(421, "Host not allowed", None)]


def test_absolute_form_target_is_400(client):
    for target in (f"http://{client.host}/api/status", "http://evil.example/api/status", "*"):
        status, resp, body = client.get(target)
        assert status == 400 and "origin-form" in body["error"], target
        assert_security_headers(resp)
    assert client.get("/api/status")[0] == 200
    # http.server reduces a leading "//" to "/": the target is a local path, never another authority.
    assert client.get("//evil.example/api/status")[0] == 404
    assert client.get("//api/status")[0] == 200


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"bare": True}, 411),  # no body, no Content-Length
        ({"raw": b"", "ctype": "application/json"}, 400),  # empty body
        ({"raw": b"  \n ", "ctype": "application/json"}, 400),  # whitespace body
        ({"raw": b"[]"}, 400),  # not an object
        ({"raw": b"null"}, 400),
        ({"raw": b"{}", "ctype": "text/plain"}, 415),
        ({"raw": b"", "ctype": ""}, 415),  # zero-length body without Content-Type
    ],
)
def test_mutation_needs_a_json_object_body(client, kwargs, code):
    entry = {"repo": "o/r", "kind": "code", "provider": "codex", "model": "gpt-6.2-sol"}
    status, _, e = client.request("POST", "/api/ledger", entry)
    assert status == 201
    status, _, _ = client.request("DELETE", f"/api/ledger/{e['id']}", **kwargs)
    assert status == code
    assert client.get(f"/api/ledger/{e['id']}")[0] == 200  # the refused delete did not happen
    status, _, _ = client.request("POST", "/api/refresh", **kwargs)
    assert status == code
    assert all(p["recorded_at"] is None for p in client.get("/api/status")[2]["providers"])  # nor the refresh


def test_short_body_is_refused(client):
    resp, body = raw_request(
        client,
        b"POST /api/refresh HTTP/1.1\r\nHost: " + client.host.encode() + b"\r\nX-QR-Token: " + TOKEN.encode()
        + b"\r\nContent-Type: application/json\r\nContent-Length: 10\r\nConnection: close\r\n\r\n{}",
    )  # fmt: skip
    assert resp.status == 400 and "shorter" in json.loads(body)["error"]


@pytest.mark.parametrize("te", [b"chunked", b"gzip, chunked"])
def test_chunked_with_content_length_is_refused(client, te):
    """Both framing headers at once is the request-smuggling shape: refuse it rather than pick one."""
    resp, body = raw_request(
        client,
        b"POST /api/refresh HTTP/1.1\r\nHost: " + client.host.encode() + b"\r\nX-QR-Token: " + TOKEN.encode()
        + b"\r\nContent-Type: application/json\r\nTransfer-Encoding: " + te + b"\r\nContent-Length: 2"
        + b"\r\nConnection: close\r\n\r\n{}",
    )  # fmt: skip
    assert resp.status == 411 and "chunked" in json.loads(body)["error"]
    assert all(p["recorded_at"] is None for p in client.get("/api/status")[2]["providers"])  # no refresh ran


def test_json_object_bodies_are_accepted(client):
    assert client.request("POST", "/api/refresh", {})[0] == 200
    assert client.request("POST", "/api/refresh", raw=b" {} ", ctype="application/json; charset=utf-8")[0] == 200


@pytest.fixture
def daily_schedule(env):
    cfg_path = env / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text().replace(
            "[providers.claude]\n", "[providers.claude]\nstop_at = { seven_day = { per_day = 13, max = 99 } }\n"
        )
    )


def test_daily_schedule_settings_survive_unreadable_history(env, client, daily_schedule):
    db = client.app.db_path
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"not a SQLite database")
    key = "providers.claude.stop_at.seven_day"
    status, _, doc = client.get("/api/settings")
    assert status == 200
    scheduled = next(s for s in doc["settings"] if s["key"] == key)
    assert scheduled["value"] is None and scheduled["schedule"]["day"] is None

    status, _, fixed = client.request("PATCH", "/api/settings", {"key": key, "value": 26})
    assert status == 200 and fixed["value"] == 26 and fixed["audit_error"]
    assert "schedule" not in fixed
    other = "providers.codex.allow_credits"
    status, _, saved = client.request("PATCH", "/api/settings", {"key": other, "value": True})
    assert status == 200 and saved["audit_error"]
    assert json.loads((env / "overrides.json").read_text())["values"] == {key: 26, other: True}

    status, _, cleared = client.request("PATCH", "/api/settings", {"key": key, "value": None})
    assert status == 200 and cleared["audit_error"]
    assert cleared["source"] == "config" and cleared["schedule"]["effective"] is None


def test_daily_schedule_in_status_settings_and_override(client, daily_schedule):
    # Before any recorded snapshot: schedule is reported with unknown effective limit / day.
    status, _, doc = client.get("/api/settings")
    assert status == 200
    by = {s["key"]: s for s in doc["settings"]}
    s7 = by["providers.claude.stop_at.seven_day"]
    assert s7["source"] == "config" and s7["value"] is None
    assert s7["schedule"] == {
        "per_day": 13.0,
        "max": 99.0,
        "pace_target": 91.0,
        "effective": None,
        "day": None,
        "days": 7,
        "label": "13%/day, max 99%",
    }

    # Record a Claude reading on day 2 (resets in 5d 12h) with 30% used (>= 26% day-2 limit).
    def claude_day2(cfg, now):
        windows = (
            Window("five_hour", 10.0, now + timedelta(hours=3), "file:test", now),
            Window("seven_day", 30.0, now + timedelta(days=5, hours=12), "file:test", now),
        )
        return ProviderReport("claude", Status.OK, "file:test", observed_at=now, windows=windows)

    client.app.sensors = {**SENSORS, "claude": claude_day2}
    assert client.request("POST", "/api/refresh", {})[0] == 200

    # /api/status attaches stop_at_schedule on seven_day only.
    _, _, st = client.get("/api/status")
    claude_windows = {w["name"]: w for w in by_name(st, "claude")["windows"]}
    assert "stop_at_schedule" not in claude_windows["five_hour"]
    assert claude_windows["seven_day"]["stop_at"] == 26
    assert claude_windows["seven_day"]["stop_at_reached"] is True
    assert claude_windows["seven_day"]["stop_at_schedule"] == {
        "per_day": 13.0,
        "max": 99.0,
        "pace_target": 91.0,
        "effective": 26.0,
        "day": 2,
        "days": 7,
        "label": "13%/day, day 2 of 7",
    }

    # /api/settings reports today's effective limit and schedule.
    _, _, doc = client.get("/api/settings")
    s7 = {s["key"]: s for s in doc["settings"]}["providers.claude.stop_at.seven_day"]
    assert s7["value"] == 26.0 and s7["source"] == "config" and s7["schedule"]["day"] == 2

    # PATCH sets a fixed number that replaces the schedule.
    status, _, updated = client.request(
        "PATCH", "/api/settings", {"key": "providers.claude.stop_at.seven_day", "value": 50}
    )
    assert status == 200
    assert updated == {
        "key": "providers.claude.stop_at.seven_day",
        "value": 50.0,
        "source": "override",
        "type": "percent",
    }
    _, _, st2 = client.get("/api/status")
    week = next(w for w in by_name(st2, "claude")["windows"] if w["name"] == "seven_day")
    assert "stop_at_schedule" not in week
    assert week["stop_at"] == 50 and week["stop_at_reached"] is False

    # Audit recorded the schedule before and the fixed number after.
    _, _, audit = client.get("/api/audit?limit=5")
    assert json.loads(audit["entries"][0]["old_json"])["schedule"]["day"] == 2
    assert json.loads(audit["entries"][0]["new_json"]) == {"value": 50.0, "source": "override"}

    # Clearing the override restores the schedule.
    status, _, cleared = client.request(
        "PATCH", "/api/settings", {"key": "providers.claude.stop_at.seven_day", "value": None}
    )
    assert status == 200 and cleared["source"] == "config" and cleared["value"] == 26.0
    assert cleared["schedule"]["label"] == "13%/day, day 2 of 7"

    client.app.clock.now += timedelta(hours=1)
    stale = by_name(client.get("/api/status")[2], "claude")
    week = next(w for w in stale["windows"] if w["name"] == "seven_day")
    assert week["stop_at"] is None and week["stop_at_reached"] is False
    assert week["stop_at_schedule"]["day"] is None
