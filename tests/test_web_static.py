"""Static checks for the web page and its demo fixtures (no server, no browser)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "src" / "quota_router" / "web"
STATIC = WEB / "static"
DEMO = WEB / "demo"

# Each GET endpoint's fixture and the top-level keys the contract gives its response.
FIXTURES = {
    "status.json": {"now", "schema_version", "providers", "plans"},
    "history-5h.json": {"now", "series", "credits"},
    "history-24h.json": {"now", "series", "credits"},
    "history-7d.json": {"now", "series", "credits"},
    "history-30d.json": {"now", "series", "credits"},
    "resets.json": {"now", "windows", "free_resets"},
    "settings.json": {"settings", "overrides_path"},
    "audit.json": {"entries"},
    "ledger.json": {"entries"},
    "ledger-rollup.json": {"prs"},
}

ISO_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def load(name: str) -> dict:
    return json.loads((DEMO / name).read_text(encoding="utf-8"))


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []
        self.style_attrs: list[str] = []
        self.inline_scripts: list[str] = []
        self.style_tags = 0
        self.handlers: list[str] = []
        self.metas: dict[str, str] = {}
        self.reload_banners: list[bool] = []
        self.reload_button_types: list[str | None] = []
        self._in_script = False
        self._script_has_src = False
        self._script_body: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if "style" in a:
            self.style_attrs.append(tag)
        self.handlers.extend(k for k in a if k.startswith("on"))
        if tag == "style":
            self.style_tags += 1
        if tag == "meta" and a.get("name"):
            self.metas[a["name"]] = a.get("content") or ""
        if "data-reload-banner" in a:
            self.reload_banners.append("hidden" in a)
        if tag == "button" and "data-reload-page" in a:
            self.reload_button_types.append(a.get("type"))
        if tag == "script":
            self._in_script = True
            self._script_has_src = bool(a.get("src"))
            self._script_body = []
            if a.get("src"):
                self.refs.append(a["src"])
        if tag == "link" and a.get("href"):
            self.refs.append(a["href"])
        if tag == "img" and a.get("src"):
            self.refs.append(a["src"])

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            body = "".join(self._script_body).strip()
            if body or not self._script_has_src:
                self.inline_scripts.append(body)
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script_body.append(data)


@pytest.fixture(scope="module")
def page() -> PageParser:
    parser = PageParser()
    parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    return parser


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_fixture_is_valid_json_with_contract_keys(name: str) -> None:
    data = load(name)
    assert isinstance(data, dict)
    assert FIXTURES[name] <= set(data), f"{name} lacks {FIXTURES[name] - set(data)}"
    if "now" in data:
        assert ISO_Z.match(data["now"])


def test_demo_dir_has_exactly_the_listed_fixtures() -> None:
    assert {p.name for p in DEMO.glob("*.json")} == set(FIXTURES)
    readme = (DEMO / "README.md").read_text(encoding="utf-8")
    for name in FIXTURES:
        assert f"`{name}`" in readme


def test_status_fixture_shape() -> None:
    status = load("status.json")
    assert status["schema_version"] == 1
    settings = {s["key"]: s["value"] for s in load("settings.json")["settings"]}
    assert {p["provider"] for p in status["providers"]} == {"claude", "codex", "gemini"}
    for p in status["providers"]:
        assert p["status"] in {"ok", "stale", "unknown"}
        prefix = f"providers.{p['provider']}"
        assert p["allow_credits"] is settings[f"{prefix}.allow_credits"]
        if p["provider"] == "claude":
            assert {w["observed_at"] for w in p["windows"]} == {p["observed_at"]}
        for w in p["windows"]:
            assert 0 <= w["used_percent"] <= 100
            assert w["stop_at"] == settings[f"{prefix}.stop_at.{w['name']}"]
            assert w["stop_at_reached"] is (w["used_percent"] >= w["stop_at"])
            assert w["resets_at"] is None or ISO_Z.match(w["resets_at"])
    for plan in status["plans"]:
        assert plan["decision"] in {"run", "wait", "hold", "veto"}
        assert isinstance(plan["reasons"], list)


@pytest.mark.parametrize("name", [n for n in FIXTURES if n.startswith("history-")])
def test_history_fixture_shape(name: str) -> None:
    data = load(name)
    projections = 0
    for s in data["series"]:
        assert {"provider", "group", "window", "points", "resets", "current_reset", "projection"} <= set(s)
        times = [t for t, _ in s["points"]]
        assert times == sorted(times)
        assert all(ISO_Z.match(t) and 0 <= v <= 100 for t, v in s["points"])
        if s["projection"] is not None:
            projections += 1
            assert {"from", "to", "basis_hours"} <= set(s["projection"])
    assert projections == 1
    assert data["credits"] and all(isinstance(v, float | int) for _, v in data["credits"][0]["points"])


def test_ledger_and_rollup_agree() -> None:
    entries = load("ledger.json")["entries"]
    kinds = {"code", "fix", "review", "plan", "data", "other"}
    assert all(e["kind"] in kinds and "quota_delta" in e for e in entries)
    for r in load("ledger-rollup.json")["prs"]:
        mine = [e for e in entries if e["repo"] == r["repo"] and e["pr"] == r["pr"]]
        assert r["jobs"] == len(mine)
        assert r["tokens"] == sum(e["tokens"] or 0 for e in mine)
        assert r["blockers"] == sum(e["blockers"] or 0 for e in mine)
        assert abs(r["usd_estimate"] - (r["coder_usd"] + r["review_usd"])) < 0.011


def test_settings_fixture_types() -> None:
    data = load("settings.json")
    for s in data["settings"]:
        assert s["source"] in {"default", "config", "override"}
        assert s["type"] in {"bool", "percent", "int"}


def test_index_has_token_placeholder(page: PageParser) -> None:
    assert page.metas.get("qr-token") == "{{QR_TOKEN}}"


def test_reload_banners_start_hidden_and_their_buttons_do_not_submit_forms(page: PageParser) -> None:
    assert page.reload_banners == [True, True]
    assert page.reload_button_types == ["button", "button"]


def test_index_has_no_inline_scripts_or_styles(page: PageParser) -> None:
    assert page.inline_scripts == []
    assert page.style_attrs == []
    assert page.style_tags == 0
    assert page.handlers == []


def test_index_references_exist(page: PageParser) -> None:
    assert page.refs
    for ref in page.refs:
        assert not re.match(r"^[a-z]+:|^//", ref), f"external reference {ref}"
        assert (STATIC / ref).is_file(), ref


def test_resets_live_on_the_history_chart_and_the_card_keeps_only_free_resets() -> None:
    # #34: the separate 7-day timeline and scheduled-resets list are gone; the free-reset inventory and forms stay.
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="resets-timeline"' not in html and 'id="resets-list"' not in html
    assert "Resets, next 7 days" not in html
    assert '<h2 id="free-resets-title">Free resets</h2>' in html
    for needed in ('id="free-resets-list"', 'id="free-add-form"', 'id="free-use-form"'):
        assert needed in html
    # Display only: the forms still send the provider id.
    assert '<option value="gemini">AGY</option>' in html
    js = "\n".join(f.read_text(encoding="utf-8") for f in (STATIC / "js").glob("*.js"))
    assert '"resets-timeline"' not in js and '"resets-list"' not in js


def test_demo_resets_fall_inside_the_charts_next_7_days() -> None:
    # The demo shows reset lines: every window's current reset is after "now" and within the 7-day future.
    from datetime import datetime, timedelta

    data = load("history-7d.json")
    now = datetime.fromisoformat(data["now"])
    for s in data["series"]:
        reset = datetime.fromisoformat(s["current_reset"])
        assert now < reset <= now + timedelta(days=7), s["window"]


def test_js_modules_resolve_and_avoid_inline_style_attributes() -> None:
    for js in (STATIC / "js").glob("*.js"):
        text = js.read_text(encoding="utf-8")
        for target in re.findall(r"""from\s+["'](\.[^"']+)["']""", text):
            assert (js.parent / target).resolve().is_file(), f"{js.name} imports missing {target}"
        # Under style-src 'self', style attributes and innerHTML markup are blocked; CSSOM is fine.
        assert 'setAttribute("style"' not in text and "innerHTML" not in text, js.name


def test_uplot_is_vendored_with_license() -> None:
    vendor = STATIC / "vendor"
    assert (vendor / "LICENSE").read_text(encoding="utf-8").startswith("The MIT License")
    head = (vendor / "uPlot.iife.min.js").read_text(encoding="utf-8")[:80]
    assert "uPlot (v1.6.32)" in head
    assert "1.6.32" in (vendor / "README.md").read_text(encoding="utf-8")


# --- behavior of the page's pure modules, run under Node when it is installed ------------------------------

NODE = shutil.which("node")
JS = STATIC / "js"


def run_node(tmp_path: Path, body: str) -> dict:
    """Run an ES module that imports the page's modules and prints one JSON result."""
    imports = "\n".join(
        f'import * as {name} from "{(JS / f"{name}.js").as_uri()}";'
        for name in ("fmt", "forms", "audit", "api", "chart")
    )
    return _run_script(tmp_path, f"{imports}\nconst out = {{}};\n{body}\nconsole.log(JSON.stringify(out));\n")


def _run_script(tmp_path: Path, source: str) -> dict:
    if NODE is None:
        pytest.skip("node is not installed")
    script = tmp_path / "check.mjs"
    script.write_text(source, encoding="utf-8")
    proc = subprocess.run(
        [NODE, str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "TZ": "America/Los_Angeles", "LANG": "en_US.UTF-8"},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_ledger_edit_patches_only_changed_fields_and_keeps_seconds(tmp_path: Path) -> None:
    out = run_node(
        tmp_path,
        """
        const entry = { repo: "example/app", pr: "731", kind: "review", round: "1", provider: "codex",
          model: "gpt-6.2-sol", tokens: "182000", usd_estimate: "0.0123", note: "old",
          started_at: fmt.toLocalInput("2026-12-10T12:00:43Z"),
          ended_at: fmt.toLocalInput("2026-12-10T12:03:19Z") };
        out.local = entry.started_at;
        out.roundTrip = fmt.fromLocalInput(entry.started_at);
        out.noteOnly = forms.ledgerPatch(entry, { ...entry, note: "new" });
        out.untouched = forms.ledgerPatch(entry, { ...entry });
        out.endedMoved = forms.ledgerPatch(entry, { ...entry, ended_at: "2026-12-10T04:05:06" });
        """,
    )
    assert out["local"] == "2026-12-10T04:00:43"
    assert out["roundTrip"] == "2026-12-10T12:00:43Z"
    assert out["noteOnly"] == {"patch": {"note": "new"}, "errors": []}
    assert out["untouched"] == {"patch": {}, "errors": []}
    assert out["endedMoved"]["patch"] == {"ended_at": "2026-12-10T12:05:06Z"}


def test_ledger_counts_use_safe_integers_and_prices_accept_any_value(tmp_path: Path) -> None:
    out = run_node(
        tmp_path,
        """
        const c = (raw, min) => forms.parseCount(raw, min);
        out.counts = ["1e3", "42", " 7 ", "", "1.5", "12abc", "9007199254740993", "-1"].map((r) => c(r, 0));
        out.prZero = c("0", 1);
        out.money = ["0.0123", "1e-3", "12", "-0.5", "abc"].map(forms.parseMoney);
        out.create = forms.ledgerCreate({ repo: "example/app", kind: "code", provider: "claude", model: "opus",
          tokens: "1e3", usd_estimate: "" });
        out.bad = forms.ledgerPatch({ tokens: "5" }, { tokens: "1.5" });
        """,
    )
    assert [c.get("value", "error") for c in out["counts"]] == [
        1000,
        42,
        7,
        None,
        "error",
        "error",
        "error",
        "error",
    ]
    assert "error" in out["prZero"]
    assert [m.get("value", "error") for m in out["money"]] == [0.0123, 0.001, 12, "error", "error"]
    assert out["create"]["body"] == {
        "repo": "example/app",
        "kind": "code",
        "provider": "claude",
        "model": "opus",
        "tokens": 1000,
    }
    assert out["bad"]["patch"] == {} and out["bad"]["errors"] == ["tokens must be a whole number"]


def test_ledger_dialog_controls_allow_seconds_and_any_price() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert re.search(r'name="usd_estimate"[^>]*step="any"', html)
    for name in ("started_at", "ended_at"):
        assert re.search(rf'type="datetime-local" name="{name}"[^>]*step="1"', html), name
    ledger = (JS / "ledger.js").read_text(encoding="utf-8")
    assert "parseInt" not in ledger and "ledgerPatch(initial, current)" in ledger


def test_audit_entries_render_as_readable_lines(tmp_path: Path) -> None:
    out = run_node(
        tmp_path,
        """
        const t = () => "T";
        const row = (action, target, old, nw) => ({ at: "2026-12-10T20:08:00Z", actor: "web", action, target,
          old_json: old === undefined ? null : JSON.stringify(old),
          new_json: nw === undefined ? null : JSON.stringify(nw) });
        const job = { id: 2, kind: "review", round: 1, model: "gpt-6.2-sol", note: "a", tokens: 10,
          updated_at: "x" };
        out.lines = [
          row("settings.set", "providers.claude.allow_credits", { value: false, source: "default" },
              { value: true, source: "override" }),
          row("settings.clear", "providers.codex.max_concurrent", { value: 3, source: "override" },
              { value: 5, source: "config" }),
          row("ledger.add", "ledger/2", undefined, job),
          row("ledger.edit", "ledger/2", job, { ...job, note: "b", updated_at: "y" }),
          row("ledger.delete", "ledger/2", job, undefined),
          row("free_resets.add", "free_resets/fr-1", undefined,
              { id: "fr-1", provider: "claude", expires_at: "2026-12-15T00:00:00Z", note: "promo" }),
          row("free_resets.use", "free_resets/fr-1", { id: "fr-1", provider: "gemini" }, undefined),
        ].map((e) => audit.auditLine(e, t));
        out.fixture = FIXTURE.entries.map((e) => audit.auditLine(e, t));
        out.json = audit.auditJson(row("settings.set", "k", { value: 1 }, { value: 2 }));
        """.replace("FIXTURE", (DEMO / "audit.json").read_text(encoding="utf-8")),
    )
    assert out["lines"] == [
        "T · web · settings · providers.claude.allow_credits: false → true",
        "T · web · settings · providers.codex.max_concurrent: 3 → 5 (override removed)",
        "T · web · ledger add #2 (review r1, gpt-6.2-sol)",
        "T · web · ledger edit #2 (review r1, gpt-6.2-sol): note a → b",
        "T · web · ledger delete #2 (review r1, gpt-6.2-sol)",
        "T · web · free reset added · Claude, expires T, “promo”",
        "T · web · free reset used · AGY",  # display name for the gemini provider (#34)
    ]
    # No raw JSON objects in any line built from the demo audit fixture; the JSON stays in the expander.
    assert out["fixture"] and not any("{" in line or '"' in line for line in out["fixture"])
    assert '"value": 1' in out["json"] and '"value": 2' in out["json"]


def test_every_mutation_sends_json_content_type_and_object_body(tmp_path: Path) -> None:
    out = run_node(
        tmp_path,
        """
        const calls = [];
        globalThis.document = { querySelector: () => ({ content: "tok" }) };
        globalThis.fetch = async (url, init) => {
          calls.push({ url, method: init.method, headers: init.headers, body: init.body ?? null });
          return { ok: true, status: 200, text: async () => "{}" };
        };
        await api.api.refresh();
        await api.api.addFreeReset({ provider: "claude", expires_at: "2027-01-01T00:00:00Z" });
        await api.api.useFreeReset("claude");
        await api.api.patchSetting("claude.probe", null);
        await api.api.addLedger({ repo: "r", kind: "code", provider: "claude", model: "opus" });
        await api.api.patchLedger(3, { note: "x" });
        await api.api.deleteLedger(3);
        await api.api.status();
        out.calls = calls;
        out.methods = Object.keys(api.api).length;
        out.empty = api.mutationBody(undefined);
        out.rejects = [[], "x", 3].map((b) => {
          try { api.mutationBody(b); return false; } catch { return true; }
        });
        """,
    )
    mutations = [c for c in out["calls"] if c["method"] != "GET"]
    assert {c["method"] for c in mutations} == {"POST", "PATCH", "DELETE"} and len(mutations) == 7
    for c in mutations:
        assert c["headers"]["Content-Type"] == "application/json", c
        assert c["headers"]["X-QR-Token"] == "tok", c
        assert isinstance(json.loads(c["body"]), dict), c
    get = next(c for c in out["calls"] if c["method"] == "GET")
    assert get["body"] is None and "X-QR-Token" not in get["headers"]
    assert out["empty"] == "{}" and out["rejects"] == [True, True, True]


def test_chart_domain_reaches_7_days_past_now_for_every_range(tmp_path: Path) -> None:
    out = run_node(
        tmp_path,
        """
        const now = Date.parse("2026-12-10T20:00:00Z") / 1000;
        out.domains = {};
        for (const range of ["5h", "24h", "7d", "30d", "bogus"]) {
          const d = chart.timeDomain(range, now);
          const samples = [d.min, (d.min + d.now) / 2, d.now, d.now + 3600, (d.now + d.max) / 2, d.max];
          const units = samples.map((t) => chart.toUnit(d, t));
          out.domains[range] = {
            past: d.now - d.min, future: d.max - d.now, nowShare: d.nowShare,
            units,
            back: units.map((u, i) => Math.round(chart.fromUnit(d, u)) - Math.round(samples[i])),
            ticks: chart.timeTicks(d, 300),
          };
        }
        out.now = now;
        """,
    )
    week = 7 * 86400
    expected_past = {"5h": 5 * 3600, "24h": 86400, "7d": week, "30d": 30 * 86400, "bogus": week}
    for rng, d in out["domains"].items():
        assert d["future"] >= week, rng  # at least 7 days into the future
        assert d["past"] == expected_past[rng], rng
        assert d["units"][0] == 0 and d["units"][-1] == 1, rng
        assert d["units"] == sorted(d["units"]) and d["units"][2] == d["nowShare"], rng
        assert d["back"] == [0] * 6, rng  # fromUnit inverts toUnit
        assert out["now"] in d["ticks"], rng  # "now" is always a tick
        assert all(out["now"] - d["past"] <= t <= out["now"] + d["future"] for t in d["ticks"]), rng
        assert d["ticks"] == sorted(set(d["ticks"])), rng
    assert out["domains"]["7d"]["nowShare"] == 0.5  # proportional when the past is at least as long as the future
    assert abs(out["domains"]["30d"]["nowShare"] - 30 / 37) < 1e-9
    assert out["domains"]["5h"]["nowShare"] == out["domains"]["24h"]["nowShare"] == 0.6  # short pasts get room


def test_chart_shows_all_quotas_by_default_with_each_upcoming_reset(tmp_path: Path) -> None:
    history = (DEMO / "history-7d.json").read_text(encoding="utf-8")
    out = run_node(
        tmp_path,
        f"""
        const data = {history};
        const now = Date.parse(data.now) / 1000;
        const d = chart.timeDomain("7d", now);
        const all = chart.selectSeries(data.series, chart.ALL);
        out.keys = chart.selectorKeys(data.series);
        out.all = all.map((s) => [s.provider, s.group, s.window]);
        out.one = chart.selectSeries(data.series, "gemini|Claude and GPT models").map((s) => s.window);
        out.none = chart.selectSeries(data.series, "nobody|").length;
        const providers = {json.dumps(load("status.json")["providers"])};
        const upcoming = chart.upcomingResets(providers, d.now);
        out.resets = upcoming.map((r) => [r.provider, r.group, r.window, r.iso, r.t]);
        const extra = ["2026-12-10T19:00:00Z", "2026-12-17T20:00:00Z",
          "2026-12-17T20:00:00Z", null].map((resets_at) => ({{ name: "weekly", resets_at }}));
        out.filtered = chart.upcomingResets([{{ provider: "codex", status: "ok", windows: extra }}], d.now)
          .map((r) => r.iso);
        out.order = chart.labelOrder(upcoming).map((i) => upcoming[i].window);
        """,
    )
    pools = ["all", "claude|", "codex|codex", "gemini|Gemini Models", "gemini|Claude and GPT models"]
    assert out["keys"] == pools
    assert len(out["all"]) == 7  # every provider window at once
    assert out["all"][:3] == [
        ["claude", None, "seven_day"],
        ["claude", None, "five_hour"],
        ["codex", "codex", "weekly"],
    ]
    assert out["one"] == ["weekly", "five_hour"] and out["none"] == 0
    resets = out["resets"]
    assert len(resets) == 7 and [r[4] for r in resets] == sorted(r[4] for r in resets)
    assert resets[0][:4] == ["gemini", "Claude and GPT models", "five_hour", "2026-12-10T21:10:00Z"]
    assert resets[-1][:4] == ["gemini", "Gemini Models", "weekly", "2026-12-14T06:40:50Z"]
    assert out["filtered"] == ["2026-12-17T20:00:00Z"]  # only the in-range one, once
    assert out["order"][:4] == ["weekly", "weekly", "seven_day", "weekly"]  # long windows claim label room first


def test_chart_label_rows_and_stop_labels(tmp_path: Path) -> None:
    out = run_node(
        tmp_path,
        """
        const box = (l, r) => ({ left: l, right: r });
        out.rows = chart.labelRows([[box(0, 50)], [box(40, 90), box(-20, 30)], [box(60, 120)], [box(10, 30)],
          [box(0, 100)], []], 2).map((x) => [x.row, x.box]);
        out.stops = chart.stopLabels([
          {stop: 95, name: "AGY 5H"}, {stop: 99, name: "Claude 7D"}, {stop: 99, name: "Codex 7D"},
          {stop: 101, name: "Codex 5H"}, {stop: 50, name: "AGY 7D"}, {stop: 95, name: "AGY 5H"},
        ], 2.4);
        """,
    )
    assert out["rows"] == [
        [0, {"left": 0, "right": 50}],
        [1, {"left": 40, "right": 90}],  # both its boxes (right, then left of its line) overlap row 0
        [0, {"left": 60, "right": 120}],
        [1, {"left": 10, "right": 30}],  # row 0 is taken there; it clears row 1's label by the gap
        [-1, None],  # no room: not drawn (the tooltip and caption still name it)
        [-1, None],  # no candidate fits inside the plot
    ]
    assert out["stops"]["lines"] == [99, 95, 50]  # 101 (off) draws nothing
    assert out["stops"]["labels"] == [
        {
            "stop": 95,
            "text": "stop Claude 7D, Codex 7D 99% · AGY 5H 95%",
            "compact": "stop 99% · 95%",
        },  # 4 points apart at 2.4 px each: one label
        {"stop": 50, "text": "stop AGY 7D 50%", "compact": "stop 50%"},
    ]


def test_antigravity_pools_have_dashboard_names_only(tmp_path: Path) -> None:
    out = run_node(
        tmp_path,
        f'import {{ stopAt }} from "{(JS / "now.js").as_uri()}";\n'
        + """
        out.names = [
          fmt.providerName("gemini"), fmt.groupName("gemini", "Gemini Models"),
          fmt.groupName("gemini", "Claude and GPT models"), fmt.groupName("gemini", "3p"),
          fmt.sourceName("gemini", "Gemini Models"), fmt.sourceName("gemini", "Claude and GPT models"),
          fmt.sourceName("gemini", "3p"), fmt.sourceName("claude", null), fmt.sourceName("codex", "codex"),
          fmt.groupName("claude", "Gemini Models"), fmt.sourceName("gemini", "constructor"),
          fmt.providerName("constructor"), fmt.windowLabel("constructor"),
        ];
        out.classes = [fmt.providerClass("gemini", "Gemini Models"),
          fmt.providerClass("gemini", "Claude and GPT models"), fmt.providerClass("gemini"),
          fmt.providerClass("claude", "Claude and GPT models"), fmt.providerClass("x"),
          fmt.providerClass("constructor"), fmt.providerClass("gemini", "constructor")];
        out.unknownStop = stopAt({name: "constructor"});
        globalThis.document = {documentElement: {}};
        globalThis.getComputedStyle = () => ({getPropertyValue: (name) => name});
        out.colorTokens = [fmt.providerColor("constructor"), fmt.providerColor("gemini", "constructor")];
        """,
    )
    assert out["names"] == [
        "AGY",
        "AGY-Gemini",
        "AGY-Claude",
        "3p",
        "AGY-Gemini",
        "AGY-Claude",
        "AGY · 3p",
        "Claude",
        "Codex",
        "Gemini Models",  # only Antigravity's pools are renamed
        "AGY · constructor",
        "constructor",
        "constructor",
    ]
    assert out["classes"] == ["p-gemini", "p-agy-claude", "p-gemini", "p-claude", "p-other", "p-other", "p-gemini"]
    assert out["unknownStop"] is None
    assert out["colorTokens"] == ["--c-other", "--c-gemini"]
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert css.count("--c-agy-claude:") == 2  # light and dark
    assert ".p-agy-claude { --pc: var(--c-agy-claude); --pc-5h: var(--c-agy-claude-5h); }" in css


# --- the whole page (main.js and its sections) on a small fake DOM, with fetch answered per route ------------

# Just enough DOM for the page's modules: elements, text, attributes, classes, events, forms by control name,
# and attribute selectors. getElementById creates a plain element for ids the test didn't build.
PAGE_PRELUDE = r"""
class FakeNode {
  constructor() { this.childNodes = []; this.parentNode = null; }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) {
    this.replaceChildren();
    if (v !== null && v !== undefined && v !== "") this.append(String(v));
  }
  append(...nodes) {
    for (const n of nodes.flat()) {
      const node = n instanceof FakeNode ? n : new FakeText(String(n));
      if (node.parentNode) node.parentNode.childNodes = node.parentNode.childNodes.filter((c) => c !== node);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  replaceChildren(...nodes) {
    for (const c of this.childNodes) c.parentNode = null;
    this.childNodes = [];
    this.append(...nodes);
  }
}
class FakeText extends FakeNode {
  constructor(text) { super(); this.data = text; }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
}
function descendants(root) {
  const out = [];
  const walk = (n) => { for (const c of n.childNodes) if (c instanceof FakeElement) { out.push(c); walk(c); } };
  walk(root);
  return out;
}
function matches(e, selector) {
  // The last compound selector only (descendant combinators are ignored); brackets may hold spaces.
  const last = /((?:\[[^\]]*\]|[^\s[])+)$/.exec(selector.trim())[1];
  if (last.startsWith("#")) return e.id === last.slice(1);
  const m = /^([a-z]*)((?:\[[^\]]+\])*)$/i.exec(last);
  if (!m) return false;
  if (m[1] && e.localName !== m[1].toLowerCase()) return false;
  for (const [, k, v] of m[2].matchAll(/\[([^=\]]+)(?:=["']?([^"'\]]*)["']?)?\]/g)) {
    if (!e.hasAttribute(k)) return false;
    if (v !== undefined && e.getAttribute(k) !== v) return false;
  }
  return true;
}
class FakeElement extends FakeNode {
  constructor(tag) {
    super();
    this.localName = tag.toLowerCase();
    this.attrs = new Map();
    this.listeners = {};
    this.className = "";
    this.style = {};
    this.dataset = {};
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.clientWidth = 320;
  }
  focus() { document.activeElement = this; }
  get id() { return this.getAttribute("id") ?? ""; }
  setAttribute(k, v) {
    v = String(v);
    if (k === "class") this.className = v;
    else this.attrs.set(k, v);
    if (k === "checked") this.checked = true;
    if (k === "value") this.value = v;
  }
  getAttribute(k) { return k === "class" ? this.className : (this.attrs.get(k) ?? null); }
  hasAttribute(k) { return k === "class" ? this.className !== "" : this.attrs.has(k); }
  removeAttribute(k) { this.attrs.delete(k); }
  get classList() {
    const self = this;
    const list = () => self.className.split(/\s+/).filter(Boolean);
    return {
      contains: (c) => list().includes(c),
      add: (...cs) => { self.className = [...new Set([...list(), ...cs])].join(" "); },
      remove: (...cs) => { self.className = list().filter((c) => !cs.includes(c)).join(" "); },
      toggle: (c, force) => {
        const want = force === undefined ? !list().includes(c) : Boolean(force);
        self.className = (want ? [...new Set([...list(), c])] : list().filter((x) => x !== c)).join(" ");
        return want;
      },
    };
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  removeEventListener() {}
  // Fire an event; resolves once every (async) listener has finished.
  fire(type) {
    const ev = { type, target: this, currentTarget: this, preventDefault() {} };
    return Promise.all((this.listeners[type] ?? []).map((fn) => fn(ev)));
  }
  get elements() {
    return { namedItem: (n) => descendants(this).find((e) => e.getAttribute("name") === n) ?? null };
  }
  reset() { for (const e of descendants(this)) if (e.hasAttribute("name")) e.value = ""; }
  querySelectorAll(selector) { return descendants(this).filter((e) => matches(e, selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  showModal() { this.open = true; }
  close() { this.open = false; }
}
const body = new FakeElement("body");
function byId(id) {
  let found = descendants(body).find((e) => e.id === id);
  if (!found) {
    found = new FakeElement("div");
    found.setAttribute("id", id);
    body.append(found);
  }
  return found;
}
function addForm(id, names, values = {}) {
  const form = new FakeElement("form");
  form.setAttribute("id", id);
  for (const name of names) {
    const input = new FakeElement("input");
    input.setAttribute("name", name);
    input.value = values[name] ?? "";
    form.append(input);
  }
  const submit = new FakeElement("button");
  submit.setAttribute("type", "submit");
  form.append(submit);
  body.append(form);
  return form;
}
const LEDGER_NAMES = ["id", "repo", "pr", "issue", "kind", "round", "provider", "model", "effort", "tokens",
  "usd_estimate", "verdict", "blockers", "started_at", "ended_at", "note"];
addForm("ledger-form", LEDGER_NAMES);
addForm("free-add-form", ["provider", "expires_at", "note"]);
addForm("free-use-form", ["provider"], { provider: "claude" });

globalThis.Node = FakeNode;
globalThis.window = globalThis;
globalThis.document = {
  body,
  documentElement: new FakeElement("html"),
  visibilityState: "visible",
  createElement: (tag) => new FakeElement(tag),
  createElementNS: (_ns, tag) => new FakeElement(tag),
  createTextNode: (text) => new FakeText(String(text)),
  getElementById: byId,
  querySelector: (s) => (s.startsWith("meta") ? { content: "tok" } : body.querySelector(s)),
  querySelectorAll: (s) => body.querySelectorAll(s),
  addEventListener() {},
};
globalThis.confirm = () => true;
globalThis.ResizeObserver = class { observe() {} disconnect() {} };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.getComputedStyle = () => ({ getPropertyValue: () => "" });
globalThis.requestAnimationFrame = () => 0;
globalThis.cancelAnimationFrame = () => {};
// Timers never run on their own; a test fires the status poll with poll().
const intervals = [];
globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
globalThis.setTimeout = () => 0; // the toast's auto-hide
globalThis.clearTimeout = () => {};
globalThis.FormData = class {
  constructor(form) { this.form = form; }
  get(n) { return this.form.elements.namedItem(n)?.value ?? null; }
};

// fetch, answered per "METHOD /path"; a route may return a promise to hold its reply.
const NOW = "2026-12-10T20:00:00Z";
const calls = [];
const routes = {
  "GET /api/status": () => ({ now: NOW, schema_version: 1, providers: [], plans: [] }),
  "GET /api/settings": () => ({ settings: [], overrides_path: "/tmp/overrides.json" }),
  "GET /api/history": () => ({ now: NOW, range: "7d", series: [], credits: [] }),
  "GET /api/resets": () => ({ now: NOW, windows: [], free_resets: [] }),
  "GET /api/audit": () => ({ entries: [] }),
  "GET /api/ledger/rollup": () => ({ prs: [] }),
  "GET /api/ledger": () => ({ entries: [] }),
};
globalThis.fetch = async (url, init = {}) => {
  const method = init.method ?? "GET";
  const path = String(url).split("?")[0];
  calls.push({ method, path, body: init.body ?? null });
  const route = routes[`${method} ${path}`];
  if (!route) return { ok: false, status: 404, text: async () => JSON.stringify({ error: `no route ${path}` }) };
  const data = await route(init, url);
  if (data && data.httpStatus) {
    const { httpStatus, ...body } = data;
    return { ok: false, status: httpStatus, text: async () => JSON.stringify(body) };
  }
  return { ok: true, status: 200, text: async () => JSON.stringify(data) };
};
const flush = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)); };
const held = () => {
  let release;
  const promise = new Promise((r) => { release = r; });
  return { promise, release };
};
const statusCalls = () => calls.filter((c) => c.method === "GET" && c.path === "/api/status").length;
const loadPage = async () => { await import(MAIN_URL); await flush(); };
const poll = () => intervals.find((i) => i.ms === 120000).fn(); // the page's status poll
const out = {};
"""


def run_page(tmp_path: Path, body: str) -> dict:
    """Load the real page (main.js) on the fake DOM after `body`'s set-up; `body` drives it and fills `out`."""
    prelude = PAGE_PRELUDE.replace("MAIN_URL", json.dumps((JS / "main.js").as_uri()))
    return _run_script(tmp_path, f"{prelude}\n{body}\nconsole.log(JSON.stringify(out));\n")


def test_token_refusal_shows_reload_without_replaying_the_mutation(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        """
        const banner = byId("reload-banner");
        banner.setAttribute("data-reload-banner", "");
        banner.hidden = true;
        const reload = new FakeElement("button");
        reload.setAttribute("data-reload-page", "");
        banner.append(reload);
        let reloads = 0;
        window.location = { reload: () => { reloads += 1; } };
        await loadPage();
        const refresh = byId("refresh-btn");
        const toast = byId("toast");
        out.initiallyHidden = banner.hidden;

        // Same HTTP status and the familiar message are insufficient without the token code.
        routes["POST /api/refresh"] = () => ({ httpStatus: 403, error: "missing or wrong X-QR-Token" });
        await refresh.fire("click");
        out.ordinaryError = [banner.hidden, toast.textContent];

        // Even a token code does not classify a different status or a GET as a rejected mutation.
        routes["POST /api/refresh"] = () => ({ httpStatus: 400, code: "invalid_page_token" });
        await refresh.fire("click");
        out.wrongStatusHidden = banner.hidden;
        const statusRoute = routes["GET /api/status"];
        routes["GET /api/status"] = () => ({ httpStatus: 403, code: "invalid_page_token", error: "Read refused" });
        poll();
        await flush();
        out.readError = [banner.hidden, toast.textContent];
        routes["GET /api/status"] = statusRoute;

        calls.length = 0;
        toast.textContent = "";
        routes["POST /api/refresh"] = () => ({
          httpStatus: 403, code: "invalid_page_token", error: "Token refused",
        });
        await refresh.fire("click");
        poll();
        await flush();
        out.beforeClick = [banner.hidden, toast.textContent, reloads];
        await reload.fire("click");
        out.afterClick = [reloads, calls.filter((c) => c.method !== "GET").length];
        """,
    )
    assert out["initiallyHidden"]
    assert out["ordinaryError"] == [True, "Refresh: missing or wrong X-QR-Token"]
    assert out["wrongStatusHidden"]
    assert out["readError"] == [True, "Status: Read refused"]
    assert out["beforeClick"] == [False, "", 0]
    assert out["afterClick"] == [1, 1]


PLAN_STATUS = """
const plan = (decision, provider) => ({ now: NOW, schema_version: 1, providers: [], plans: [{ project: "p",
  role: "coder", decision, provider, model: provider ? "gpt-6.2-sol" : null, effort: provider ? "high" : null,
  wait_until: null, reasons: [] }] });
"""


def test_now_card_shows_the_project_error_instead_of_no_roles(tmp_path: Path) -> None:
    # #9 r1 B5: an empty role makes /api/status (v1) return no plans plus plans_error; the card shows that error
    # as text, not "The project defines no roles."
    out = run_page(
        tmp_path,
        """
        const error = "/p/.quota-router.toml: roles.reviewer.candidates must be a non-empty list <b>x</b>";
        let reply = { now: NOW, schema_version: 1, providers: [], plans: [], plans_error: error };
        routes["GET /api/status"] = () => reply;
        await loadPage();
        const plans = byId("plans");
        out.withError = plans.textContent;
        out.items = plans.querySelectorAll("li").length;
        out.markup = plans.querySelectorAll("b").length;
        reply = { now: NOW, schema_version: 1, providers: [], plans: [] };
        poll();
        await flush();
        out.withoutError = plans.textContent;
        """,
    )
    assert out["withError"] == (
        "Project error: /p/.quota-router.toml: roles.reviewer.candidates must be a non-empty list <b>x</b>"
    )
    assert out["items"] == 1 and out["markup"] == 0  # one text item; the error is never parsed as markup
    assert out["withoutError"] == "The project defines no roles."


def test_setting_change_marks_plans_updating_and_reloads_status(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        PLAN_STATUS
        + """
        let allow = true;
        let reply = () => plan("run", "codex");
        routes["GET /api/status"] = () => reply();
        routes["GET /api/settings"] = () => ({ overrides_path: "/x", settings: [
          { key: "providers.codex.allow_credits", value: allow, source: "override", type: "bool" }] });
        routes["PATCH /api/settings"] = (init) => {
          allow = JSON.parse(init.body).value;
          return { key: "providers.codex.allow_credits", value: allow, source: "override", type: "bool",
            audit_error: "change saved, but its audit entry was not written (OperationalError)" };
        };
        await loadPage();
        const plans = byId("plans");
        out.before = plans.textContent;
        const box = byId("settings-list");
        const checkbox = () => box.querySelector("input[type=checkbox]");

        // Turn credits off; hold the status reply to see what the page shows meanwhile.
        const gate = held();
        reply = () => gate.promise.then(() => plan("veto", null));
        const seen = statusCalls();
        checkbox().checked = false;
        checkbox().fire("change");
        await flush();
        out.during = plans.textContent;
        out.reloaded = statusCalls() - seen;
        out.toast = byId("toast").textContent;
        out.toastWarn = byId("toast").classList.contains("toast-warn");
        gate.release();
        await flush();
        out.after = plans.textContent;

        // A refused change leaves the plans alone and doesn't reload the status.
        routes["PATCH /api/settings"] = () => ({ httpStatus: 400, error: "nope" });
        const before = statusCalls();
        checkbox().checked = true;
        checkbox().fire("change");
        await flush();
        out.refused = plans.textContent;
        out.refusedReloads = statusCalls() - before;
        """,
    )
    assert out["before"] == "coderrunCodex · gpt-6.2-sol · high"
    assert out["reloaded"] == 1
    assert out["during"] == "coderupdating…"  # never the old "run" while the new status is on its way
    assert out["after"] == "coderveto"
    assert out["toastWarn"]
    assert out["toast"].startswith("providers.codex.allow_credits saved. Warning: change saved")
    assert out["refused"] == "coderveto" and out["refusedReloads"] == 0


def test_free_reset_changes_and_refresh_reload_the_plans(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        PLAN_STATUS
        + """
        let reply = () => plan("wait", null);
        routes["GET /api/status"] = () => reply();
        routes["POST /api/free-resets"] = () => ({ id: "fr-1", provider: "claude",
          expires_at: "2026-12-20T18:00:00Z", note: null });
        routes["POST /api/free-resets/use"] = () => ({ id: "fr-1", provider: "claude",
          expires_at: "2026-12-20T18:00:00Z", note: null,
          audit_error: "change saved, but its audit entry was not written (OperationalError)" });
        await loadPage();
        const plans = byId("plans");
        const toast = byId("toast");

        // Add: plans go to "updating…" until the status returns; a clean save is a plain toast.
        let gate = held();
        reply = () => gate.promise.then(() => plan("run", "claude"));
        const add = byId("free-add-form");
        add.elements.namedItem("provider").value = "claude";
        add.elements.namedItem("expires_at").value = "2026-12-20T10:00:00";
        add.fire("submit");
        await flush();
        out.addDuring = plans.textContent;
        out.addToast = [toast.textContent, toast.classList.contains("toast-warn")];
        gate.release();
        await flush();
        out.addAfter = plans.textContent;

        // Add again, saved but without its audit row: a warning toast, and the change still reads as saved.
        routes["POST /api/free-resets"] = () => ({ id: "fr-2", provider: "claude",
          expires_at: "2026-12-21T18:00:00Z", note: null,
          audit_error: "change saved, but its audit entry was not written (OperationalError)" });
        add.elements.namedItem("provider").value = "claude";
        add.elements.namedItem("expires_at").value = "2026-12-21T10:00:00";
        await add.fire("submit");
        await flush();
        out.addWarnToast = [toast.textContent, toast.classList.contains("toast-warn")];

        // Use, twice in a row: the later status wins even when the earlier reply arrives last.
        const first = held();
        const second = held();
        reply = () => first.promise.then(() => plan("run", "claude"));
        byId("free-use-form").fire("submit");
        await flush();
        reply = () => second.promise.then(() => plan("veto", null));
        byId("free-use-form").fire("submit");
        await flush();
        out.useDuring = plans.textContent;
        out.useToast = [toast.textContent, toast.classList.contains("toast-warn")];
        second.release();
        await flush();
        first.release();
        await flush();
        out.useAfter = plans.textContent;

        // Refresh: "updating…" until the status read after the refresh arrives. Like the server, the POST
        // records the new reading, which later status reads return.
        const refreshed = held();
        routes["POST /api/refresh"] = () => refreshed.promise.then(() => {
          reply = () => plan("run", "codex");
          return plan("run", "codex");
        });
        byId("refresh-btn").fire("click");
        await flush();
        out.refreshDuring = plans.textContent;
        refreshed.release();
        await flush();
        out.refreshAfter = plans.textContent;
        """,
    )
    assert out["addDuring"] == "coderupdating…" and out["addAfter"] == "coderrunClaude · gpt-6.2-sol · high"
    assert out["addToast"] == ["Added a Claude free reset.", False]
    assert out["addWarnToast"][1]
    assert out["addWarnToast"][0].startswith("Added a Claude free reset. Warning: change saved")
    assert out["useDuring"] == "coderupdating…"
    assert out["useToast"][1] and out["useToast"][0].startswith("Used a Claude free reset. Warning: change saved")
    assert out["useAfter"] == "coderveto"
    assert out["refreshDuring"] == "coderupdating…" and out["refreshAfter"] == "coderrunCodex · gpt-6.2-sol · high"


def test_saved_with_warning_toast_survives_a_failed_reload(tmp_path: Path) -> None:
    # #7: a change saved without its audit row shows a warning toast; the status and audit reloads that follow
    # fail. The load error is shown beside the warning, not in its place.
    out = run_page(
        tmp_path,
        """
        const timers = [];
        globalThis.setTimeout = (fn) => { timers.push(fn); return timers.length; };
        const warning = "change saved, but its audit entry was not written (OperationalError)";
        routes["GET /api/settings"] = () => ({ overrides_path: "/x", settings: [
          { key: "claude.probe", value: false, source: "default", type: "bool" }] });
        routes["PATCH /api/settings"] = () => ({ key: "claude.probe", value: true, source: "override",
          type: "bool", audit_error: warning });
        routes["POST /api/free-resets/use"] = () => ({ id: "fr-1", provider: "claude",
          expires_at: "2026-12-20T18:00:00Z", note: null, audit_error: warning });
        await loadPage();
        const toast = byId("toast");
        const shown = () => ({ text: toast.textContent, lines: toast.childNodes.map((c) => c.textContent),
          error: toast.classList.contains("toast-error"), warn: toast.classList.contains("toast-warn"),
          hidden: toast.hidden });
        const down = () => ({ httpStatus: 503, error: "database is locked" });

        // Setting saved with a warning; the status and audit reloads fail.
        routes["GET /api/status"] = down;
        routes["GET /api/audit"] = down;
        const checkbox = byId("settings-list").querySelector("input[type=checkbox]");
        checkbox.checked = true;
        await checkbox.fire("change");
        await flush();
        out.setting = shown();

        // An info toast replaces the warning; a later error then stands alone.
        routes["GET /api/status"] = () => ({ now: NOW, schema_version: 1, providers: [], plans: [] });
        routes["POST /api/refresh"] = () => ({ now: NOW, schema_version: 1, providers: [], plans: [] });
        await byId("refresh-btn").fire("click");
        await flush();
        out.info = shown();
        routes["GET /api/status"] = down;
        poll();
        await flush();
        out.errorAfterInfo = shown();

        // Free reset used with a warning, then the status reload fails: same.
        routes["GET /api/audit"] = () => ({ entries: [] });
        await byId("free-use-form").fire("submit");
        await flush();
        out.freeReset = shown();

        // Once the toast has timed out, the warning is gone: a later error stands alone.
        timers.at(-1)();
        out.timedOut = shown();
        poll();
        await flush();
        out.errorAfterTimeout = shown();
        """,
    )
    warning = "change saved, but its audit entry was not written (OperationalError)"
    setting = out["setting"]
    assert setting["lines"][0] == f"claude.probe saved. Warning: {warning}."
    assert setting["lines"][1] in ("Status: database is locked", "Audit: database is locked")
    assert setting["error"] and not setting["warn"] and not setting["hidden"]
    assert out["info"]["text"] == "Readings refreshed." and not out["info"]["warn"]
    assert out["errorAfterInfo"]["text"] == "Status: database is locked" and out["errorAfterInfo"]["error"]
    assert out["freeReset"]["lines"] == [
        f"Used a Claude free reset. Warning: {warning}.",
        "Status: database is locked",
    ]
    assert out["freeReset"]["error"] and not out["freeReset"]["hidden"]
    assert out["timedOut"]["hidden"]
    assert out["errorAfterTimeout"]["text"] == "Status: database is locked"
    assert not out["errorAfterTimeout"]["hidden"]


@pytest.mark.parametrize("with_poll", [False, True])
def test_busy_refresh_waits_for_the_running_refresh_without_retrying(tmp_path: Path, with_poll: bool) -> None:
    out = run_page(
        tmp_path,
        PLAN_STATUS
        + f"const withPoll = {json.dumps(with_poll)};"
        + """
        routes["GET /api/status"] = () => plan("run", "codex");
        await loadPage();
        const btn = byId("refresh-btn");
        const toast = byId("toast");
        const state = () => [btn.disabled, btn.textContent, byId("plans").textContent, toast.textContent];
        const recorded = held();
        const latePoll = held();
        const waits = [];
        routes["POST /api/refresh"] = () => ({ httpStatus: 429, error: "a refresh is already running" });
        routes["GET /api/status"] = (_, url) => {
          waits.push(url);
          if (waits.length > 1) return latePoll.promise.then(() => ({ httpStatus: 500, error: "poll failed" }));
          if (!url.includes("after_refresh=1")) return plan("run", "codex");
          return recorded.promise.then(() => plan("veto", null));
        };
        calls.length = 0;
        const click = btn.fire("click");
        await flush();
        out.waiting = state();
        btn.fire("click");
        if (withPoll) poll();
        await flush();
        out.duringPoll = state();
        out.waits = waits.slice();
        out.posts = calls.filter((c) => c.method === "POST").length;
        calls.length = 0;
        recorded.release();
        await click;
        await flush();
        out.done = state();
        latePoll.release();
        await flush();
        out.afterFailure = state();
        out.reads = calls.map((c) => c.path).sort();
        """,
    )
    assert out["waiting"] == out["duringPoll"] == [True, "Refreshing…", "coderupdating…", ""]
    assert out["done"] == [False, "Refresh", "coderveto", "Latest readings loaded."]
    assert out["afterFailure"] == out["done"]
    assert out["waits"] == ["/api/status?after_refresh=1"]
    assert out["posts"] == 1
    assert out["reads"] == ["/api/history", "/api/resets", "/api/settings"]


def test_poll_during_refresh_cannot_restore_the_old_plan(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        PLAN_STATUS
        + """
        let reply = () => plan("run", "codex");
        routes["GET /api/status"] = () => reply();
        await loadPage();
        const plans = byId("plans");
        out.before = plans.textContent;

        // A poll starts before the click and is still in flight when Refresh is clicked.
        const early = held();
        reply = () => early.promise.then(() => plan("run", "codex"));
        poll();
        await flush();
        reply = () => plan("run", "codex");

        // Hold the refresh's collection; the early poll returns meanwhile, then another poll fires; both read
        // the old recorded "run".
        const collecting = held();
        routes["POST /api/refresh"] = () => collecting.promise.then(() => {
          reply = () => plan("veto", null); // what the refresh recorded
          calls.push({ method: "DONE", path: "/api/refresh" });
          return plan("veto", null);
        });
        byId("refresh-btn").fire("click");
        await flush();
        out.collecting = plans.textContent;
        early.release();
        await flush();
        out.afterEarlyPoll = plans.textContent;
        poll();
        await flush();
        out.afterPoll = plans.textContent;
        collecting.release();
        await flush();
        out.after = plans.textContent;
        out.toast = byId("toast").textContent;
        const done = calls.findIndex((c) => c.method === "DONE");
        out.readAfterPost = calls.slice(done + 1).some((c) => c.method === "GET" && c.path === "/api/status");
        """,
    )
    assert out["before"] == "coderrunCodex · gpt-6.2-sol · high"
    assert out["collecting"] == "coderupdating…"
    assert out["afterEarlyPoll"] == "coderupdating…"  # a read from before the click is discarded
    assert out["afterPoll"] == "coderupdating…"  # a read that started during collection can't clear it
    assert out["after"] == "coderveto" and out["toast"] == "Readings refreshed."
    assert out["readAfterPost"]  # a status read started after the POST completed


def test_ledger_edit_dialog_patches_only_what_the_user_changed(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        """
        const entry = { id: 5, repo: "example/app", pr: null, issue: null, kind: "review", round: 1,
          provider: "codex", model: "gpt-6.2-sol", effort: "xhigh", tokens: 182000, usd_estimate: 0.0123,
          verdict: "approve", blockers: 0, started_at: "2026-12-10T12:00:43Z", ended_at: "2026-12-10T12:03:19Z",
          note: "old", quota_delta: null };
        routes["GET /api/ledger"] = () => ({ entries: [entry] });
        routes["PATCH /api/ledger/5"] = (init) => ({ ...entry, ...JSON.parse(init.body) });
        await loadPage();
        const edit = byId("ledger-rollup").querySelector("button[aria-label='Edit entry 5']");
        await edit.fire("click");
        const form = byId("ledger-form");
        out.opened = byId("ledger-dialog").open;
        out.populated = ["started_at", "usd_estimate", "kind"].map((n) => form.elements.namedItem(n).value);
        form.elements.namedItem("note").value = "new";
        await form.fire("submit");
        await flush();
        out.patches = calls.filter((c) => c.method === "PATCH").map((c) => JSON.parse(c.body));
        // Saving again without touching anything sends nothing.
        await edit.fire("click");
        await form.fire("submit");
        await flush();
        out.patchCount = calls.filter((c) => c.method === "PATCH").length;
        """,
    )
    assert out["opened"] is True
    assert out["populated"] == ["2026-12-10T04:00:43", "0.0123", "review"]
    # Only the note: the populated controls are the baseline, so untouched times and the price aren't re-sent.
    assert out["patches"] == [{"note": "new"}]
    assert out["patchCount"] == 1


def test_audit_list_shows_readable_lines_with_json_only_in_details(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        """
        routes["GET /api/audit"] = () => ({ entries: [
          { at: NOW, actor: "web", action: "settings.set", target: "providers.claude.allow_credits",
            old_json: JSON.stringify({ value: false, source: "default" }),
            new_json: JSON.stringify({ value: true, source: "override" }) },
          { at: NOW, actor: "cli", action: "ledger.add", target: "ledger/2", old_json: null,
            new_json: JSON.stringify({ id: 2, kind: "review", round: 1, model: "gpt-6.2-sol" }) },
        ] });
        await loadPage();
        const items = byId("audit-list").childNodes;
        out.lines = items.map((li) =>
          li.childNodes.filter((c) => c.localName !== "details").map((c) => c.textContent).join(""));
        out.details = items.map((li) => li.querySelector("pre")?.textContent ?? null);
        """,
    )
    lines = out["lines"]
    assert len(lines) == 2
    assert lines[0].endswith(" · web · settings · providers.claude.allow_credits: false → true"), lines[0]
    assert lines[1].endswith(" · cli · ledger add #2 (review r1, gpt-6.2-sol)"), lines[1]
    assert not any("{" in line or '"' in line for line in lines)  # no raw JSON in the visible line
    assert '"value": true' in out["details"][0] and '"model": "gpt-6.2-sol"' in out["details"][1]


# Capture the chart options and data delivered to uPlot by the page.
CHART_PRELUDE = """
globalThis.getComputedStyle = () => ({ getPropertyValue: (k) => COLORS[k] ?? "" });
globalThis.devicePixelRatio = 1;
const plots = [];
globalThis.uPlot = class {
  constructor(opts, data, node) { this.opts = opts; this.data = data; this.node = node; plots.push(this); }
  destroy() {}
  setSize() {}
};
const usagePlot = () => plots.findLast((p) => p.node === byId("history-chart"));
// The window toggles, as index.html has them: 7D on, 5H off until the page says otherwise.
const windowButtons = Object.fromEntries(["7d", "5h"].map((w) => {
  const button = new FakeElement("button");
  button.setAttribute("data-window", w);
  button.dataset.window = w;
  byId("history-windows").append(button);
  return [w, button];
}));
const toggleWindow = (w) => windowButtons[w].fire("click");
const pressed = () => Object.fromEntries(
  Object.entries(windowButtons).map(([w, b]) => [w, b.getAttribute("aria-pressed")]));
const rangeButton = (range) => {
  const button = new FakeElement("button");
  button.setAttribute("data-range", range);
  button.dataset.range = range;
  byId("history-ranges").append(button);
  return button;
};
function canvas(plot, width = 320) {
  const paths = [], labels = [];
  let path;
  const ctx = {
    save() {}, restore() {}, rect() {}, clip() {}, fillRect() {}, fillText(text) { labels.push(text); },
    measureText: (t) => ({ width: t.length * 6 }),
    setLineDash(dash) { this.dash = dash; },
    beginPath() { path = []; },
    moveTo(x, y) { path.push([x, y]); },
    lineTo(x, y) { path.push([x, y]); },
    stroke() { paths.push({ path, color: this.strokeStyle, dash: this.dash, offset: this.lineDashOffset ?? 0 }); },
  };
  const bbox = { left: 0, top: 0, width, height: 100 };
  const valToPos = (v, axis) => axis === "x" ? plot.opts.scales.x.fwd(v) * width : 100 - v;
  const u = { ctx, bbox, valToPos, over: new FakeElement("div"), cursor: {} };
  const hooks = (name) => {
    for (const plugin of plot.opts.plugins) for (const hook of plugin.hooks[name] ?? []) hook(u);
  };
  hooks("draw");
  return { paths, labels, hooks, u };
}
"""


def run_chart_page(tmp_path: Path, body: str) -> dict:
    light_css = (STATIC / "app.css").read_text().split("@media", 1)[0]
    colors = dict(re.findall(r"(--[\w-]+): (#[0-9a-fA-F]{6});", light_css))
    return run_page(tmp_path, f"const COLORS = {json.dumps(colors)};\n" + CHART_PRELUDE + body)


def test_history_chart_shows_all_quotas_now_and_reset_lines_in_series_colors(tmp_path: Path) -> None:
    # #34 on the real page: "All quotas" is the default selection, the x axis runs 7 days past now, and each
    # upcoming reset is a vertical line in its series' color (Antigravity's pools in their own steps).
    history = (DEMO / "history-7d.json").read_text(encoding="utf-8")
    out = run_chart_page(
        tmp_path,
        f"""
        routes["GET /api/status"] = () => ({json.dumps(load("status.json"))});
        const data = {history};
        routes["GET /api/history"] = () => data;
        await loadPage();
        out.defaultLabels = usagePlot().opts.series.slice(1).map((s) => s.label);
        await toggleWindow("5h");  // #52: 5H starts hidden; the checks below cover every window.
        const chips = byId("history-providers").childNodes;
        out.chips = chips.map((c) => [c.textContent, c.getAttribute("aria-checked")]);
        const main = usagePlot();
        const now = Date.parse(data.now) / 1000;
        const x = main.opts.scales.x;
        out.range = x.range().map((t) => t - now);
        out.labels = main.opts.series.slice(1).map((s) => s.label);
        out.ariaLabel = byId("history-chart").getAttribute("aria-label");
        out.caption = byId("history-caption").textContent;

        // Run the overlay's draw hook on a recording canvas: collect the vertical lines right of "now".
        const {{ paths, labels, u: {{ bbox }} }} = canvas(main, 1000);
        out.stopLabels = labels.filter((label) => label.startsWith("stop ")).join(" ");
        out.shortStroke = main.opts.series.find((s) => s.label === "AGY-Claude 5H").stroke;
        out.longStroke = main.opts.series.find((s) => s.label === "AGY-Claude 7D").stroke;
        const lines = paths.filter((p) => p.path.length === 2 && p.path[0][0] === p.path[1][0])
          .map((p) => ({{ px: p.path[0][0], color: p.color, dashed: p.dash.length > 0 }}));
        const nowPx = x.fwd(now) * bbox.width;
        out.nowLine = lines.filter((l) => Math.abs(l.px - nowPx) < 1e-6).map((l) => [l.color, l.dashed]);
        out.future = lines.filter((l) => l.px > nowPx + 1e-6)
          .map((l) => [Math.round(x.bwd(l.px / bbox.width)) - now, l.color, l.dashed]);

        // Narrowing to one pool still works.
        await chips.find((c) => c.textContent === "AGY-Claude").fire("click");
        const narrowed = plots.findLast((p) => p.opts.series[1].label !== "Balance");
        out.narrowed = narrowed.opts.series.slice(1).map((s) => s.label);
        out.narrowedChecked = byId("history-providers").childNodes
          .filter((c) => c.getAttribute("aria-checked") === "true").map((c) => c.textContent);
        """,
    )
    assert out["chips"] == [
        ["All quotas", "true"],
        ["Claude", "false"],
        ["Codex", "false"],
        ["AGY-Gemini", "false"],
        ["AGY-Claude", "false"],
    ]
    assert out["defaultLabels"] == ["Claude 7D", "Codex 7D", "AGY-Gemini 7D", "AGY-Claude 7D"]
    assert out["range"] == [-7 * 86400, 7 * 86400]
    assert out["labels"] == [
        "Claude 7D",
        "Claude 5H",
        "Codex 7D",
        "AGY-Gemini 7D",
        "AGY-Gemini 5H",
        "AGY-Claude 7D",
        "AGY-Claude 5H",
    ]
    assert out["ariaLabel"] == "All quotas: usage over the last 7d and resets over the next 7 days"
    assert out["shortStroke"] == "#665fb5"  # opaque 5H trace in the pool's lighter light-theme shade (#52)
    assert out["longStroke"] == "#47418c"  # the 7D trace keeps the pool color
    assert all(name in out["stopLabels"] for name in ("Claude 7D", "Codex 7D", "AGY 5H"))
    assert out["nowLine"] == [["#0b0b0b", False]]  # "now" is marked by a solid ink line
    # Each window's reported reset: seconds after now, its series' color (5H in the lighter shade), dashed.
    assert out["future"] == [
        [4200, "#665fb5", True],  # AGY-Claude 5H, 21:10
        [7200, "#f19875", True],  # Claude 5H, 22:00
        [13250, "#669ee2", True],  # AGY-Gemini 5H, 23:40:50
        [159413, "#1baf7a", True],  # Codex weekly
        [195000, "#47418c", True],  # AGY-Claude weekly
        [219600, "#eb6834", True],  # Claude 7D
        [297650, "#2a78d6", True],  # AGY-Gemini weekly
    ]
    assert "AGY-Gemini 7D last read 40%" in out["caption"] and "AGY-Claude 5H last read 6%" in out["caption"]
    assert "Gemini Models" not in out["caption"] and "Dashed vertical lines mark the resets" in out["caption"]
    assert out["narrowed"] == ["7D", "5H"] and out["narrowedChecked"] == ["AGY-Claude"]


def test_history_window_toggles_default_to_7d_and_govern_every_pools_lines(tmp_path: Path) -> None:
    # #52: 7D on and 5H off by default for every pool. Each toggle shows or hides its windows' traces, reset lines,
    # projections, stop guides and caption lines, and the legend (uPlot's, from the series) follows.
    history = (DEMO / "history-7d.json").read_text(encoding="utf-8")
    out = run_chart_page(
        tmp_path,
        f"""
        routes["GET /api/status"] = () => ({json.dumps(load("status.json"))});
        const data = {history};
        routes["GET /api/history"] = () => data;
        await loadPage();
        const now = Date.parse(data.now) / 1000;
        const read = () => {{
          const plot = usagePlot();
          const x = plot.opts.scales.x;
          const {{ paths, labels, hooks, u }} = canvas(plot, 1000);
          const nowPx = x.fwd(now) * 1000;
          const resets = paths.filter((p) => p.dash.length && p.path.length === 2 && p.path[0][0] === p.path[1][0]
            && p.path[0][0] > nowPx + 1e-6).map((p) => [Math.round(x.bwd(p.path[0][0] / 1000)) - now, p.color]);
          // Hover the AGY-Claude 5H reset (21:10) and read the tooltip swatches' classes.
          hooks("ready");
          u.cursor.left = x.fwd(now + 4200) * 1000;
          hooks("setCursor");
          const tip = u.over.childNodes[0];
          return {{
            pressed: pressed(),
            series: plot.opts.series.slice(1).map((s) => [s.label, s.stroke]),
            resets,
            labels,
            tip: tip.hidden ? [] : tip.childNodes.map((row) => [row.childNodes[0].className, row.textContent]),
            caption: byId("history-caption").textContent,
          }};
        }};
        out.initial = read();
        await toggleWindow("5h");
        out.both = read();
        await toggleWindow("7d");
        out.fiveOnly = read();
        const usagePlots = () => plots.filter((p) => p.node === byId("history-chart")).length;
        const built = usagePlots();
        await toggleWindow("5h");
        const empty = () => ({{
          built: usagePlots() > built,
          text: byId("history-chart").textContent,
          caption: byId("history-caption").textContent,
          pressed: pressed(),
        }});
        out.none = empty();
        out.emptyLabel = byId("history-chart").getAttribute("aria-label");
        poll();  // A status poll redraws with the same choice.
        await flush();
        out.polled = empty();
        """,
    )
    initial, both, five = out["initial"], out["both"], out["fiveOnly"]
    long_resets = [[159413, "#1baf7a"], [195000, "#47418c"], [219600, "#eb6834"], [297650, "#2a78d6"]]
    short_resets = [[4200, "#665fb5"], [7200, "#f19875"], [13250, "#669ee2"]]

    assert initial["pressed"] == {"7d": "true", "5h": "false"}
    assert initial["series"] == [
        ["Claude 7D", "#eb6834"],
        ["Codex 7D", "#1baf7a"],
        ["AGY-Gemini 7D", "#2a78d6"],
        ["AGY-Claude 7D", "#47418c"],
    ]
    assert initial["resets"] == long_resets and initial["tip"] == []
    assert "74% at reset" in initial["labels"]  # Claude 7D's projection
    assert not any("5H" in label for label in initial["labels"])  # no 5H reset label or stop guide
    assert "5H" not in initial["caption"] and "Projection (display only)" in initial["caption"]

    assert both["pressed"] == {"7d": "true", "5h": "true"}
    assert both["series"] == [
        ["Claude 7D", "#eb6834"],
        ["Claude 5H", "#f19875"],
        ["Codex 7D", "#1baf7a"],
        ["AGY-Gemini 7D", "#2a78d6"],
        ["AGY-Gemini 5H", "#669ee2"],
        ["AGY-Claude 7D", "#47418c"],
        ["AGY-Claude 5H", "#665fb5"],
    ]
    assert sorted(both["resets"]) == sorted(long_resets + short_resets)
    # The three 5H resets sit within the hover radius at this width; each swatch takes its pool's 5H shade.
    assert [row[0] for row in both["tip"]] == [
        "swatch p-agy-claude swatch-5h",
        "swatch p-claude swatch-5h",
        "swatch p-gemini swatch-5h",
    ]
    names = ["AGY-Claude 5H ", "Claude 5H ", "AGY-Gemini 5H "]
    assert [row[1].startswith(name) for row, name in zip(both["tip"], names, strict=True)] == [True] * 3
    assert "AGY-Claude 5H last read 6%" in both["caption"] and "AGY-Claude 7D last read 66%" in both["caption"]

    assert five["pressed"] == {"7d": "false", "5h": "true"}
    assert five["series"] == [["Claude 5H", "#f19875"], ["AGY-Gemini 5H", "#669ee2"], ["AGY-Claude 5H", "#665fb5"]]
    assert five["resets"] == short_resets
    assert not any("at reset" in label or "7D" in label for label in five["labels"])
    assert "7D" not in five["caption"] and "Projection" not in five["caption"]

    assert out["emptyLabel"] == out["none"]["text"]
    for view in (out["none"], out["polled"]):
        assert view == {
            "built": False,
            "text": "5H and 7D are hidden. Turn on a hidden window to show usage.",
            "caption": "",
            "pressed": {"7d": "false", "5h": "false"},
        }


def test_history_window_toggles_while_loading_and_when_all_readings_are_hidden(tmp_path: Path) -> None:
    history = (DEMO / "history-7d.json").read_text(encoding="utf-8")
    out = run_chart_page(
        tmp_path,
        f"""
        const pending = held();
        routes["GET /api/history"] = () => pending.promise;
        await loadPage();
        await toggleWindow("5h");
        out.both = pressed();
        await toggleWindow("7d");
        out.fiveOnly = pressed();
        pending.release({history});
        await flush();
        const chips = byId("history-providers").childNodes;
        await chips.find((c) => c.textContent === "Codex").fire("click");
        const chart = byId("history-chart");
        out.text = chart.textContent;
        out.label = chart.getAttribute("aria-label");
        """,
    )
    assert out["both"] == {"7d": "true", "5h": "true"}
    assert out["fiveOnly"] == {"7d": "false", "5h": "true"}
    assert out["label"] == out["text"] == "7D is hidden. Turn on a hidden window to show usage."


def test_history_window_keyboard_focus_stays_inside_each_button_in_both_themes() -> None:
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    focus = re.search(r"#history-windows button:focus-visible\s*\{([^}]+)\}", css)
    assert focus
    assert "outline: 3px solid currentColor;" in focus[1]
    assert "outline-offset: -5px;" in focus[1]
    for block in css.split("@media (prefers-color-scheme: dark)", 1):
        tokens = dict(re.findall(r"(--[\w-]+): (#[0-9a-fA-F]{6});", block))
        assert _contrast(tokens["--ink"], tokens["--surface"]) >= 3
        assert _contrast(tokens["--accent-ink"], tokens["--accent"]) >= 3


def test_history_window_toggles_are_text_buttons_with_7d_pressed() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    group = re.search(r'<div class="segmented" id="history-windows" role="group"[^>]*>(.*?)</div>', html, re.S)
    assert group, "window toggle group"
    button = r'<button type="button" data-window="(\w+)" aria-pressed="(\w+)">([^<]+)</button>'
    buttons = re.findall(button, group[1])
    assert buttons == [("7d", "true", "7D"), ("5h", "false", "5H")]


def _hex_rgb(color: str) -> tuple[float, float, float]:
    return tuple(int(color[i : i + 2], 16) / 255 for i in (1, 3, 5))


def _contrast(a: str, b: str) -> float:
    def luminance(color: str) -> float:
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in _hex_rgb(color)]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_five_hour_shades_are_lighter_same_hue_and_readable_in_both_themes() -> None:
    # #52: each pool's 5H line is a lighter shade of its 7D hue, distinct from it and readable on the card, in both
    # themes; the 7D (pool) colors are unchanged.
    import colorsys

    css = (STATIC / "app.css").read_text(encoding="utf-8")
    light, rest = css.split("@media (prefers-color-scheme: dark)", 1)
    dark = rest.split("\n}\n", 1)[0]
    pools = {
        "light": {"claude": "#eb6834", "codex": "#1baf7a", "gemini": "#2a78d6", "agy-claude": "#47418c"},
        "dark": {"claude": "#d95926", "codex": "#199e70", "gemini": "#3987e5", "agy-claude": "#86b6ef"},
    }
    for theme, block in (("light", light), ("dark", dark)):
        tokens = dict(re.findall(r"(--[\w-]+): (#[0-9a-fA-F]{6});", block))
        surface = tokens["--surface"]
        for key in ("claude", "codex", "gemini", "agy-claude", "other"):
            base, short = tokens[f"--c-{key}"], tokens[f"--c-{key}-5h"]
            if key in pools[theme]:
                assert base == pools[theme][key], (theme, key)
            h0, l0, _ = colorsys.rgb_to_hls(*_hex_rgb(base))
            h1, l1, _ = colorsys.rgb_to_hls(*_hex_rgb(short))
            hue_gap = abs(h1 - h0) * 360
            assert min(hue_gap, 360 - hue_gap) < 3, (theme, key)  # same hue, up to hex rounding
            assert l1 >= l0 + 0.06, (theme, key)  # lighter
            assert _contrast(short, base) >= 1.3, (theme, key)  # tells apart from the 7D line
            assert _contrast(short, surface) >= 2.0, (theme, key)  # still reads against the card


def test_history_staggered_samples_preserve_real_gaps(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        const points = (minutes, values) => minutes.map((m, i) =>
          [new Date(Date.parse(NOW) + m * 60000).toISOString(), values[i]]);
        const series = [
          {provider: "claude", window: "seven_day", points: points([-30,-20,-10,0], [12,13,null,15])},
          {provider: "codex", window: "weekly", points: points([-29,-19,-9], [42,43,44])},
        ];
        routes["GET /api/history"] = () => ({now: NOW, series});
        await loadPage();
        const plot = usagePlot();
        out.values = plot.data.slice(1).map((col) => Array.from(col, (v) => v === undefined ? "absent" : v));
        out.labels = plot.opts.series.slice(1).map((s) => s.label);
        """,
    )
    assert out["values"] == [
        [12, "absent", 13, "absent", None, "absent", 15],
        ["absent", 42, "absent", 43, "absent", 44, "absent"],
    ]
    assert out["labels"] == ["Claude 7D", "Codex 7D"]


def test_history_resets_follow_latest_windows_outside_lookback(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        const short = rangeButton("5h");
        routes["GET /api/status"] = () => ({now: NOW, providers: [
          {provider: "claude", status: "unknown", windows: []},
          {provider: "codex", status: "stale", windows: [
            {name: "weekly", used_percent: 28, observed_at: "2026-12-10T12:00:00Z",
              resets_at: "2026-12-14T20:00:00Z"},
            {name: "five_hour", used_percent: 98, resets_at: "2026-12-10T19:00:00Z"},
            {name: "monthly", used_percent: 48, resets_at: "2026-12-17T20:00:01Z"},
          ]},
        ]});
        routes["GET /api/history"] = () => ({now: NOW, series: [
          {provider: "claude", window: "five_hour", points: [[NOW, 9]], current_reset: "2026-12-10T22:00:00Z"},
        ]});
        await loadPage();
        await toggleWindow("5h");
        await short.fire("click");
        await flush();
        const caption = () => byId("history-caption").textContent;
        out.caption = caption();
        const chips = byId("history-providers").childNodes;
        await chips.find((c) => c.textContent === "Codex")?.fire("click");
        out.narrowed = caption();
        const plot = usagePlot();
        out.resetColors = canvas(plot).paths.filter((p) => p.dash.length && p.path[0][0] === p.path[1][0])
          .map((p) => p.color);
        """,
    )
    assert out["resetColors"] == ["#1baf7a"]
    assert "Claude 5H last read 9%" in out["caption"]
    assert "Codex 7D last reported reset" in out["caption"]
    assert "Claude 5H resets" not in out["caption"] and "Codex 5H" not in out["caption"]
    assert "monthly" not in out["caption"]
    assert "No readings in this range" in out["narrowed"] and "Codex 7D last reported reset" in out["narrowed"]


def test_history_poll_advances_now_and_replaces_reset_markers(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        let now = NOW;
        let deadline = "2026-12-10T21:00:00Z";
        routes["GET /api/status"] = () => ({now, providers: [{provider: "claude", status: "ok",
          windows: [{name: "five_hour", used_percent: 10, resets_at: deadline}]}]});
        routes["GET /api/history"] = () => ({now: NOW, series: [{provider: "claude", window: "five_hour",
          points: [[NOW, 10]], current_reset: "2026-12-10T21:00:00Z"}]});
        await loadPage();
        await toggleWindow("5h");
        function times() {
          const plot = usagePlot();
          const {paths} = canvas(plot);
          return paths.filter((p) => p.path[0][0] === p.path[1][0])
            .map((p) => new Date(plot.opts.scales.x.bwd(p.path[0][0] / 320) * 1000).toISOString());
        }
        out.before = times();
        now = "2026-12-10T22:00:00Z";
        deadline = "2026-12-11T02:00:00Z";
        poll();
        await flush();
        out.after = times();
        """,
    )
    assert out["before"] == ["2026-12-10T20:00:00.000Z", "2026-12-10T21:00:00.000Z"]
    assert out["after"] == ["2026-12-10T22:00:00.000Z", "2026-12-11T02:00:00.000Z"]


@pytest.mark.parametrize("range_name", ["5h", "24h"])
def test_history_projection_crosses_now_at_time_interpolated_usage(tmp_path: Path, range_name: str) -> None:
    out = run_chart_page(
        tmp_path,
        f'const range = "{range_name}";\n'
        + """
        const short = rangeButton(range);
        const from = ["2026-12-10T19:30:00Z", 20], to = ["2026-12-10T22:00:00Z", 80];
        routes["GET /api/status"] = () => ({now: NOW, providers: [{provider: "claude", status: "ok",
          windows: [{name: "five_hour", used_percent: 20, resets_at: to[0]}]}]});
        routes["GET /api/history"] = () => ({now: NOW, series: [{provider: "claude", window: "five_hour",
          points: [from], current_reset: to[0], projection: {from, to, basis_hours: 1}}]});
        await loadPage();
        await toggleWindow("5h");
        await short.fire("click");
        await flush();
        const plot = usagePlot();
        const {paths, u} = canvas(plot);
        const line = paths.find((p) => p.path[0][0] !== p.path.at(-1)[0] && p.path[0][1] !== p.path.at(-1)[1]);
        const x = u.valToPos(Date.parse(NOW)/1000, "x");
        const i = line.path.findIndex(([px]) => px >= x);
        const [x0,y0] = line.path[i-1], [x1,y1] = line.path[i];
        out.atNow = 100 - (y0 + (y1-y0)*(x-x0)/(x1-x0));
        out.caption = byId("history-caption").textContent;
        """,
    )
    assert out["atNow"] == pytest.approx(32)
    assert "scale changes at the solid now line" in out["caption"]


def test_history_coincident_and_nearby_resets_share_tooltip_and_interleave_colors(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        const deadline = "2026-12-10T21:00:00Z";
        const windows = ["Gemini Models", "Claude and GPT models"].map((group) =>
          ({name: "five_hour", group, used_percent: 50, resets_at: deadline}));
        const close = {name: "five_hour", used_percent: 20, resets_at: "2026-12-10T21:20:00Z"};
        routes["GET /api/status"] = () => ({now: NOW, providers: [
          {provider: "gemini", status: "ok", windows}, {provider: "claude", status: "ok", windows: [close]}]});
        const series = [...windows.map((w) => ({provider: "gemini", ...w})), {provider: "claude", ...close}]
          .map((w) => ({...w, window: w.name, points: [[NOW,w.used_percent]], current_reset: w.resets_at}));
        routes["GET /api/history"] = () => ({now: NOW, series});
        await loadPage();
        await toggleWindow("5h");
        const plot = usagePlot();
        const {paths, hooks, u} = canvas(plot);
        const x = u.valToPos(Date.parse(deadline)/1000, "x");
        const lines = paths.filter((p) => p.dash.length && p.path[0][0] === p.path[1][0]);
        out.marks = lines.map((p) => [p.color, p.path[0][0]-x, p.dash, p.offset]);
        hooks("ready");
        u.cursor.left = x;
        hooks("setCursor");
        out.tooltip = u.over.textContent;
        """,
    )
    marks = out["marks"]
    # Five-hour resets draw in each pool's lighter 5H shade (#52).
    assert [p[0] for p in marks] == ["#669ee2", "#665fb5", "#f19875"]
    assert marks[0][1] == marks[1][1] == 0 and 0 < marks[2][1] < 1
    # Check the painted dash phases at their true coordinates, including at least one exclusive pixel per stroke.
    phases = [{y for y in range(100) if (y + offset) % sum(dash) < dash[0]} for _, _, dash, offset in marks]
    assert all(phase - set.union(*(phases[:i] + phases[i + 1 :])) for i, phase in enumerate(phases))
    assert all(label in out["tooltip"] for label in ("AGY-Gemini 5H", "AGY-Claude 5H", "Claude 5H resets"))


def test_plans_why_renders_reasons_verbatim(tmp_path: Path) -> None:
    reasons = [
        "gemini/gemini-4-neon: gemini reports no windows in group 'Gemini Models'",
        "windows[0] weekly at 100%",
        "configured window seven_day is not in the reading",
        "codex/sol: configured window weekly (orchestrator floor) is not in the reading; "
        "configured window weekly is not in the reading extra is not in the reading",
    ]
    out = run_page(
        tmp_path,
        f"""
        const plans = [{{role: "coder", decision: "hold", reasons: {json.dumps(reasons)}}}];
        routes["GET /api/status"] = () => ({{now: NOW, providers: [], plans}});
        await loadPage();
        const why = byId("plans").querySelector("details");
        out.reasons = why.querySelectorAll("li").map((item) => item.textContent);
        """,
    )
    assert out["reasons"] == reasons


def test_settings_audit_and_ledger_use_dashboard_window_labels(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        f"""
        routes["GET /api/settings"] = () => ({json.dumps(load("settings.json"))});
        routes["GET /api/audit"] = () => ({json.dumps(load("audit.json"))});
        routes["GET /api/ledger"] = () => ({json.dumps(load("ledger.json"))});
        routes["GET /api/ledger/rollup"] = () => ({json.dumps(load("ledger-rollup.json"))});
        await loadPage();
        out.settings = byId("settings-list").textContent;
        out.audit = byId("audit-list").textContent;
        for (const b of byId("ledger-rollup").querySelectorAll("button")) await b.fire("click");
        out.ledger = byId("ledger-rollup").textContent;
        """,
    )
    assert "Stop new jobs at, 5H" in out["settings"] and "Stop new jobs at, 7D" in out["settings"]
    assert "AGY 7D stop threshold" in out["audit"]
    assert all(s in out["ledger"] for s in ("Claude 5H", "Claude 7D", "Codex 7D"))
    assert (STATIC / "index.html").read_text().count('<option value="gemini">AGY</option>') == 3


def test_fractional_reset_keeps_projection_only_for_matching_history_second(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        const from = [NOW, 20], to = ["2026-12-10T22:00:00Z", 80];
        let reset = "2026-12-10T22:00:00.500000Z";
        routes["GET /api/status"] = () => ({now: NOW, providers: [{provider: "claude", status: "ok",
          windows: [{name: "five_hour", used_percent: 20, resets_at: reset}]}]});
        routes["GET /api/history"] = () => ({now: NOW, series: [{provider: "claude", window: "five_hour",
          points: [from], projection: {from, to, basis_hours: 1}}]});
        await loadPage();
        await toggleWindow("5h");
        const shown = () => ({
          line: canvas(usagePlot()).paths.some((p) => p.path[0][1] === 80 && p.path.at(-1)[1] === 20),
          caption: byId("history-caption").textContent.includes("reaches 80% at its reset"),
        });
        out.sameSecond = shown();
        reset = "2026-12-10T21:59:59.999999Z";
        poll();
        await flush();
        out.differentSecond = shown();
        """,
    )
    assert out["sameSecond"] == {"line": True, "caption": True}
    assert out["differentSecond"] == {"line": False, "caption": False}


def test_new_history_after_failed_status_poll_advances_chart_time(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        const status = {now: NOW, providers: [{provider: "claude", status: "ok", windows: [
          {name: "five_hour", used_percent: 10, resets_at: "2026-12-10T21:00:00Z"},
          {name: "seven_day", used_percent: 25, resets_at: "2026-12-10T23:00:00Z"}]}]};
        routes["GET /api/status"] = () => status;
        let at = NOW;
        routes["GET /api/history"] = () => ({now: at, series: [{provider: "claude",
          window: "five_hour", points: [[at, 10]]}]});
        await loadPage();
        await toggleWindow("5h");
        routes["GET /api/status"] = () => ({httpStatus: 503, error: "unavailable"});
        at = "2026-12-10T22:00:00Z";
        poll();
        await flush();
        const plot = usagePlot();
        out.last = plot.data[0].at(-1);
        out.position = plot.opts.scales.x.fwd(out.last);
        out.caption = byId("history-caption").textContent;
        """,
    )
    assert out["last"] == 1796940000  # 22:00Z, from the poll's new History response
    assert out["position"] == 0.5  # exactly on "now" on the 7d axis
    assert "Claude 5H resets" not in out["caption"]
    assert "Claude 7D resets" in out["caption"] and "in 1h 00m" in out["caption"]


def test_history_omits_projection_when_endpoints_serialize_to_same_second(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        const from = [NOW, 20], to = [NOW, 80];
        routes["GET /api/status"] = () => ({now: NOW, providers: [{provider: "claude", status: "ok",
          windows: [{name: "five_hour", used_percent: 20, resets_at: "2026-12-10T20:00:00.500000Z"}]}]});
        routes["GET /api/history"] = () => ({now: NOW, series: [{provider: "claude", window: "five_hour",
          points: [from], projection: {from, to, basis_hours: 1}}]});
        await loadPage();
        await toggleWindow("5h");
        const {paths, labels} = canvas(usagePlot());
        out.finite = paths.every((p) => p.path.every((point) => point.every(Number.isFinite)));
        out.labels = labels;
        out.caption = byId("history-caption").textContent;
        """,
    )
    assert out["finite"]
    assert "80% at reset" not in out["labels"]
    assert "reaches 80% at its reset" not in out["caption"]


@pytest.mark.parametrize(("first", "latest", "span"), [("5h", "24h", 86400), ("30d", "5h", 18000)])
def test_older_range_and_status_replies_cannot_rewind_history(
    tmp_path: Path, first: str, latest: str, span: int
) -> None:
    out = run_chart_page(
        tmp_path,
        f'const first = rangeButton("{first}"), latest = rangeButton("{latest}");\n'
        + """
        const history = (at) => ({now: at, series: [{provider: "codex", window: "weekly", points: [[at, 25]]}]});
        routes["GET /api/history"] = () => history(NOW);
        await loadPage();
        const delayedRange = held(), delayedStatus = held();
        routes["GET /api/status"] = () => delayedStatus.promise;
        poll();
        await flush();
        routes["GET /api/history"] = () => delayedRange.promise;
        await first.fire("click");
        const fresh = "2026-12-10T22:00:00Z";
        routes["GET /api/history"] = () => history(fresh);
        await latest.fire("click");
        await flush();
        delayedRange.release(history(NOW));
        delayedStatus.release({now: NOW, providers: [], plans: []});
        await flush();
        const plot = usagePlot();
        out.last = plot.data[0].at(-1);
        out.limits = plot.opts.scales.x.range().map((t) => t - Date.parse(fresh) / 1000);
        """,
    )
    assert out["last"] == 1796940000
    assert out["limits"] == [-span, 7 * 86400]


def test_poll_preserves_keyboard_focus_on_quota_chip(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        routes["GET /api/history"] = () => ({now: NOW, series: [
          {provider: "claude", window: "five_hour", points: [[NOW, 25]]}]});
        await loadPage();
        const chips = byId("history-providers");
        chips.childNodes[1].focus(); // Keyboard focus and chart selection can differ.
        poll();
        await flush();
        out.focus = chips.childNodes[1] === document.activeElement;
        out.selection = chips.childNodes[0].getAttribute("aria-checked");
        """,
    )
    assert out == {"focus": True, "selection": "true"}


def test_settings_validation_and_colliding_7d_labels(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        """
        const key = (w) => "providers.codex.stop_at." + w;
        let keys = ["weekly"];
        routes["GET /api/settings"] = () => ({settings: keys.map((w) =>
          ({key: key(w), value: 95, type: "percent", source: "override"}))});
        routes["PATCH /api/settings"] = (init) => {
          const {key, value} = JSON.parse(init.body);
          out.patch = [key, value];
          return {httpStatus: 400, error: `/tmp/overrides.json: ${key}: ${key} must be a finite number above 0`};
        };
        await loadPage();
        keys = ["weekly", "seven_day", "five_hour.extra"];
        const box = byId("settings-list");
        const input = box.querySelector("input");
        input.value = "0";
        await input.fire("change");
        await flush();
        out.error = byId("toast").textContent;
        out.labels = box.querySelectorAll("label").map((e) => e.textContent);
        out.meta = box.querySelectorAll("code").map((e) => e.textContent);
        out.resets = box.querySelectorAll("button").map((e) => e.getAttribute("aria-label"));
        await box.querySelectorAll("button")[1].fire("click");
        """,
    )
    assert out["error"] == "Codex 7D stop threshold must be a finite number above 0"
    assert out["labels"] == [
        "Stop new jobs at, 7D (weekly)",
        "Stop new jobs at, 7D (seven_day)",
        "Stop new jobs at, five_hour.extra",
    ]
    assert out["meta"][:2] == ["Codex 7D stop threshold (weekly)", "Codex 7D stop threshold (seven_day)"]
    assert out["resets"][:2] == [f"Reset {name} to config" for name in out["meta"][:2]]
    assert out["patch"] == ["providers.codex.stop_at.seven_day", None]


def test_daily_schedule_in_now_settings_and_audit(tmp_path: Path) -> None:
    schedule = {
        "per_day": 13.0,
        "max": 99.0,
        "pace_target": 91.0,
        "effective": 26.0,
        "day": 2,
        "days": 7,
        "label": "13%/day, day 2 of 7",
    }
    out = run_page(
        tmp_path,
        f"""
        const sched = {json.dumps(schedule)};
        routes["GET /api/status"] = () => ({{
          now: NOW,
          schema_version: 1,
          providers: [{{
            provider: "claude",
            status: "ok",
            windows: [{{
              name: "seven_day",
              group: null,
              used_percent: 30,
              resets_at: "2026-12-16T07:00:00Z",
              stop_at: 26,
              stop_at_reached: true,
              stop_at_schedule: sched,
            }}],
            details: {{}},
          }}],
          plans: [],
        }});
        routes["GET /api/settings"] = () => ({{
          settings: [{{
            key: "providers.claude.stop_at.seven_day",
            value: 26,
            source: "config",
            type: "percent",
            schedule: sched,
          }}],
        }});
        routes["PATCH /api/settings"] = (init) => {{
          const {{key, value}} = JSON.parse(init.body);
          out.patch = [key, value];
          return {{key, value, source: "override", type: "percent"}};
        }};
        await loadPage();
        const nowBox = byId("now-providers");
        const nowSpans = nowBox.querySelectorAll("span");
        const tick = nowSpans.find((e) => e.classList.contains("bar-stop"));
        out.tick = tick?.getAttribute("title") ?? null;
        out.tickLeft = tick?.style.left ?? null;
        out.stopText = nowSpans.find((e) => e.classList.contains("window-stop"))?.textContent ?? null;
        out.badges = nowSpans.filter((e) => e.classList.contains("badge")).map((e) => e.textContent);
        const setBox = byId("settings-list");
        const input = setBox.querySelector("input");
        out.inputVal = input.value;
        out.placeholder = input.getAttribute("placeholder");
        out.scheduleNote =
          setBox.querySelectorAll("span").find((e) => e.classList.contains("setting-schedule"))?.textContent
          ?? null;
        input.value = "50";
        await input.fire("change");
        await flush();
        """,
    )
    assert out["tick"] == "stop_at 26% (13%/day, day 2 of 7)"
    assert out["tickLeft"] == "26%"
    assert out["stopText"] == " · stop 26% (13%/day, day 2 of 7)"
    assert "at stop_at" in out["badges"]
    assert out["inputVal"] == "" and out["placeholder"] == "26"
    assert out["scheduleNote"] == "schedule: 26% today (13%/day, day 2 of 7, max 99%)"
    assert out["patch"] == ["providers.claude.stop_at.seven_day", 50]

    # Pure JS checks: stopAt with unknown effective schedule returns null, and auditWhat formats schedule diffs.
    pure = run_node(
        tmp_path,
        f"""
        const {{ stopAt }} = await import("{(JS / "now.js").as_uri()}");
        out.unknownStop = stopAt({{stop_at: null, stop_at_schedule: {{effective: null}}}});
        out.audit = audit.auditWhat({{
          action: "settings.set",
          target: "providers.claude.stop_at.seven_day",
          old_json: JSON.stringify({{value: 26, source: "config", schedule: {json.dumps(schedule)}}}),
          new_json: JSON.stringify({{value: 50, source: "override"}}),
        }});
        """,
    )
    assert pure["unknownStop"] is None
    assert pure["audit"] == "settings · Claude 7D stop threshold: 26% (13%/day, day 2 of 7) → 50"


def test_daily_schedule_follows_refresh_poll_and_external_override(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        let day = null, fixed = null;
        const schedule = () => ({
          per_day: 13, max: 99, day, effective: day && day * 13,
          label: day ? `13%/day, day ${day} of 7` : "13%/day, max 99%",
        });
        routes["GET /api/status"] = () => ({now: NOW, providers: [{
          provider: "claude", status: day ? "ok" : "unknown",
          windows: day ? [{name: "seven_day", used_percent: 30, resets_at: "2026-12-16T07:00:00Z",
            stop_at: fixed ?? schedule().effective, stop_at_reached: 30 >= (fixed ?? schedule().effective),
            stop_at_schedule: fixed ? undefined : schedule()}] : [],
        }]});
        routes["GET /api/settings"] = () => ({settings: [{
          key: "providers.claude.stop_at.seven_day", type: "percent", source: fixed ? "override" : "config",
          value: fixed ?? schedule().effective, schedule: fixed ? undefined : schedule(),
        }]});
        routes["GET /api/history"] = () => ({now: NOW, series: day ? [
          {provider: "claude", window: "seven_day", points: [[NOW, 30]]},
        ] : []});
        routes["POST /api/refresh"] = () => { day = 2; return {}; };
        await loadPage();
        const settings = byId("settings-list");
        out.initial = settings.textContent;
        const read = () => ({
          settings: settings.textContent,
          now: byId("now-providers").querySelectorAll("span").find(e => e.classList.contains("bar-stop"))
            ?.getAttribute("title"),
          guide: canvas(usagePlot()).labels.find(l => l.startsWith("stop ")),
          caption: byId("history-caption").textContent,
        });
        await byId("refresh-btn").fire("click");
        out.refreshed = read();
        day = 3;
        poll();
        await flush();
        out.polled = read();
        fixed = 45;
        poll();
        await flush();
        out.fixed = read();
        // A separate Settings failure must not replace the status limit with the default chart guide.
        fixed = null;
        routes["GET /api/settings"] = () => ({httpStatus: 503, error: "unavailable"});
        day = 4;
        poll();
        await flush();
        out.noSettings = read();
        """,
    )
    assert "day unknown" in out["initial"]
    for view, day, limit in [(out["refreshed"], 2, 26), (out["polled"], 3, 39)]:
        assert f"{limit}% today (13%/day, day {day} of 7" in view["settings"]
        assert view["now"] == f"stop_at {limit}% (13%/day, day {day} of 7)"
        assert view["guide"] == f"stop Claude 7D {limit}%"
        assert f"(stop at {limit}%)" in view["caption"]
    assert out["noSettings"]["guide"] == "stop Claude 7D 52%"
    assert "(stop at 52%)" in out["noSettings"]["caption"]
    assert "schedule" not in out["fixed"]["settings"]
    assert out["fixed"]["now"] == "stop_at 45%"
    assert out["fixed"]["guide"] == "stop Claude 7D 45%"
    assert "(stop at 45%)" in out["fixed"]["caption"]


def test_entering_todays_limit_saves_a_fixed_override(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        """
        const key = "providers.claude.stop_at.seven_day";
        let row = {key, value: 26, source: "config", type: "percent",
          schedule: {effective: 26, label: "13%/day, day 2 of 7", max: 99}};
        routes["GET /api/settings"] = () => ({settings: [row]});
        routes["PATCH /api/settings"] = (init) => {
          out.patch = JSON.parse(init.body);
          row = {...out.patch, source: "override", type: "percent"};
          return row;
        };
        await loadPage();
        const box = byId("settings-list");
        const input = box.querySelector("input");
        // Browsers fire change only if the committed value differs from the initial value.
        const initial = input.value;
        input.value = "26";
        if (input.value !== initial) await input.fire("change");
        await flush();
        out.source = box.textContent;
        out.value = box.querySelector("input").value;
        """,
    )
    assert out["patch"] == {"key": "providers.claude.stop_at.seven_day", "value": 26}
    assert "Reset to config" in out["source"] and "schedule" not in out["source"]
    assert out["value"] == "26"


def test_stops_and_badges_follow_status_during_failed_slow_or_conflicting_settings(tmp_path: Path) -> None:
    out = run_chart_page(
        tmp_path,
        """
        let limit = 45, used = 55;
        const settings = value => ({settings: [
          {key: "providers.claude.stop_at.seven_day", type: "percent", value, source: "override"},
          {key: "providers.codex.allow_credits", type: "bool", value: false, source: "config"},
        ]});
        routes["GET /api/settings"] = () => settings(45);
        routes["GET /api/status"] = () => ({now: NOW, providers: [
          {provider: "claude", status: "ok", windows: [
            {name: "seven_day", used_percent: used, stop_at: limit, stop_at_reached: used >= limit},
          ]},
          {provider: "codex", status: "ok", allow_credits: true, windows: [
            {name: "weekly", used_percent: 100, stop_at: 99, stop_at_reached: true},
          ]},
        ]});
        routes["GET /api/history"] = () => ({now: NOW, series: [
          {provider: "claude", window: "seven_day", points: [[NOW, used]]},
        ]});
        const read = () => {
          const now = byId("now-providers");
          return {
            stop: now.querySelectorAll("span").find(e => e.classList.contains("bar-stop")).getAttribute("title"),
            warn: now.textContent.includes("at stop_at"),
            credits: now.textContent.includes("on credits"),
            guide: canvas(usagePlot()).labels.find(l => l.startsWith("stop ")),
            last: usagePlot().data[1].at(-1),
            caption: byId("history-caption").textContent,
          };
        };
        await loadPage();
        routes["GET /api/settings"] = () => ({httpStatus: 503, error: "unavailable"});
        poll();
        await flush();
        out.failed = read();

        const delayed = held();
        routes["GET /api/settings"] = () => delayed.promise;
        limit = 65;
        used = 60;
        poll();
        await flush();
        out.waiting = read();
        delayed.release(settings(35));
        await flush();
        out.conflicting = read();
        out.formValue = byId("settings-list").querySelector("input").value;
        """,
    )
    assert out["failed"]["warn"] and out["failed"]["credits"]
    assert out["failed"]["stop"] == "stop_at 45%"
    assert out["failed"]["guide"] == "stop Claude 7D 45%"
    assert "(stop at 45%)" in out["failed"]["caption"]
    assert out["waiting"]["stop"] == "stop_at 65%" and not out["waiting"]["warn"]
    assert out["waiting"]["guide"] == "stop Claude 7D 65%" and out["waiting"]["last"] == 60
    assert "(stop at 65%)" in out["waiting"]["caption"]
    assert out["formValue"] == "35" and out["conflicting"] == out["waiting"]


def test_settings_poll_preserves_focused_and_dirty_fields_while_schedule_rolls_over(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        """
        let day = 2;
        routes["GET /api/settings"] = () => ({settings: [
          {key: "providers.claude.stop_at.five_hour", type: "percent", value: 35, source: "config"},
          {key: "providers.claude.max_concurrent", type: "int", value: 2, source: "config"},
          {key: "providers.claude.stop_at.seven_day", type: "percent", value: day * 13, source: "config",
            schedule: {label: `13%/day, day ${day} of 7`, effective: day * 13, max: 99}},
        ]});
        await loadPage();
        const box = byId("settings-list");
        const [focused, draft] = box.querySelectorAll("input");
        focused.focus();
        draft.value = "4";
        day = 3;
        poll();
        await flush();
        const inputs = box.querySelectorAll("input");
        out.focus = inputs[0] === document.activeElement;
        out.draft = inputs[1].value;
        out.schedule = inputs[2].getAttribute("placeholder");
        out.note = box.textContent;
        """,
    )
    assert out["focus"] and out["draft"] == "4"
    assert out["schedule"] == "39" and "day 3 of 7" in out["note"]


def test_rejected_stop_is_restored_before_settings_reload_and_superseding_poll(tmp_path: Path) -> None:
    out = run_page(
        tmp_path,
        """
        const row = {key: "providers.claude.stop_at.seven_day", type: "percent", value: 35, source: "config"};
        const read = () => byId("settings-list").querySelector("input");
        routes["GET /api/settings"] = () => ({settings: [row]});
        routes["PATCH /api/settings"] = () => ({httpStatus: 400, error: "above 0 required"});
        await loadPage();
        const delayed = held();
        routes["GET /api/settings"] = () => delayed.promise;
        read().value = "0";
        await read().fire("change");
        await flush();
        out.pending = read().value;
        routes["GET /api/settings"] = () => ({settings: [row]});
        poll();
        await flush();
        out.polled = read().value;
        delayed.release({settings: [{...row, value: 15}]});
        await flush();
        out.final = read().value;
        """,
    )
    assert out == {"pending": "35", "polled": "35", "final": "35"}
