"""Static checks for the web page and its demo fixtures (no server, no browser)."""

from __future__ import annotations

import json
import re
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
