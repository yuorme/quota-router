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
    assert {p["provider"] for p in status["providers"]} == {"claude", "codex", "gemini"}
    for p in status["providers"]:
        assert p["status"] in {"ok", "stale", "unknown"}
        for w in p["windows"]:
            assert 0 <= w["used_percent"] <= 100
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
    if NODE is None:
        pytest.skip("node is not installed")
    imports = "\n".join(
        f'import * as {name} from "{(JS / f"{name}.js").as_uri()}";' for name in ("fmt", "forms", "audit", "api")
    )
    script = tmp_path / "check.mjs"
    script.write_text(
        f"{imports}\nconst out = {{}};\n{body}\nconsole.log(JSON.stringify(out));\n", encoding="utf-8"
    )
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
        "T · web · free reset used · Gemini",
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
