"""Project configuration: `.quota-router.toml`, found by walking up from the working directory.

[roles.reviewer]
description = "Adversarial PR review"      # optional
exclude_authors = true                     # honor `plan --exclude MODEL`
allow_wait = true                          # without it, a role that can't start now gets `hold`, not `wait`
candidates = [
  { provider = "claude", model = "opus", effort = "high", tier = 2 },
  { provider = "gemini", model = "gemini-4-neon", effort = "high", group = "Gemini Models" },
]

`tier` defaults to 1. The lowest tier with a runnable candidate wins.
`group` limits a candidate to one vendor pool's windows (the GROUP column of `status`); windows without a
group (Claude's) always count. Without it, every window the provider reports counts.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .policy import PROVIDER_NAMES

PROJECT_FILE = ".quota-router.toml"


class ProjectError(ValueError):
    pass


@dataclass(frozen=True)
class Candidate:
    provider: str
    model: str
    effort: str
    group: str | None = None
    tier: int = 1

    @property
    def label(self) -> str:
        return f"{self.provider}/{self.model}"


@dataclass(frozen=True)
class Role:
    name: str
    candidates: tuple[Candidate, ...]
    exclude_authors: bool = False
    allow_wait: bool = False
    description: str | None = None

    def __post_init__(self) -> None:
        # An empty role is a configuration error (exit 2), never a silent hold: a role always has a candidate.
        if not self.candidates:
            raise ProjectError(f"roles.{self.name}.candidates must be a non-empty list")


@dataclass(frozen=True)
class Project:
    path: Path
    roles: dict[str, Role]


def _text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise ProjectError(f"{key} must be a non-empty string, got {value!r}")
    return value


def _bool(value: object, key: str) -> bool:
    if not isinstance(value, bool):
        raise ProjectError(f"{key} must be true or false, got {value!r}")
    return value


def _candidate(value: object, key: str) -> Candidate:
    if not isinstance(value, dict):
        raise ProjectError(f"{key} must be a table like {{ provider = ..., model = ..., effort = ... }}")
    allowed = {"provider", "model", "effort", "group", "tier"}
    for k in value:
        if k not in allowed:
            raise ProjectError(f"unknown key {key}.{k}")
    for k in ("provider", "model", "effort"):
        if k not in value:
            raise ProjectError(f"{key} is missing {k}")
    provider = _text(value["provider"], f"{key}.provider")
    if provider not in PROVIDER_NAMES:
        raise ProjectError(f"{key}.provider: unknown provider {provider!r} (known: {', '.join(PROVIDER_NAMES)})")
    tier = value.get("tier", 1)
    if isinstance(tier, bool) or not isinstance(tier, int) or tier < 1:
        raise ProjectError(f"{key}.tier must be a positive integer, got {tier!r}")
    return Candidate(
        provider=provider,
        model=_text(value["model"], f"{key}.model"),
        effort=_text(value["effort"], f"{key}.effort"),
        group=_text(value["group"], f"{key}.group") if "group" in value else None,
        tier=tier,
    )


def _role(name: str, value: object) -> Role:
    key = f"roles.{name}"
    if not isinstance(value, dict):
        raise ProjectError(f"[{key}] must be a table")
    allowed = {"candidates", "exclude_authors", "allow_wait", "description"}
    for k in value:
        if k not in allowed:
            raise ProjectError(f"unknown key {key}.{k}")
    raw = value.get("candidates")
    if not isinstance(raw, list) or not raw:
        raise ProjectError(f"{key}.candidates must be a non-empty list")
    return Role(
        name=name,
        candidates=tuple(_candidate(c, f"{key}.candidates[{i}]") for i, c in enumerate(raw)),
        exclude_authors=_bool(value["exclude_authors"], f"{key}.exclude_authors")
        if "exclude_authors" in value
        else False,
        allow_wait=_bool(value["allow_wait"], f"{key}.allow_wait") if "allow_wait" in value else False,
        description=_text(value["description"], f"{key}.description") if "description" in value else None,
    )


def parse_project(data: dict, path: Path) -> Project:
    for k in data:
        if k != "roles":
            raise ProjectError(f"unknown key {k!r}")
    roles = data.get("roles", {})
    if not isinstance(roles, dict):
        raise ProjectError("[roles] must be a table")
    return Project(path=path, roles={name: _role(name, value) for name, value in roles.items()})


def find_project(start: Path) -> Path | None:
    """Return the nearest `.quota-router.toml` in `start` or one of its parents."""
    start = start.resolve()
    for d in (start, *start.parents):
        candidate = d / PROJECT_FILE
        if candidate.is_file():
            return candidate
    return None


def load_project(path: Path) -> Project:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ProjectError(f"{path}: {e}") from e
    try:
        return parse_project(data, path)
    except ProjectError as e:
        raise ProjectError(f"{path}: {e}") from e
