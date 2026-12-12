# quota-router: rules for coding agents

`quota-router` reads AI coding plans' vendor-reported usage limits and plans which model to use next.
See README.md for the commands, sensors and JSON schema.

## Threat model
- The tool runs on the user's own machine, as the user.
- Vendor CLIs are trusted, but they may return malformed, partial or contradictory data, which must fail closed.
- Several `quota-router` calls from the user's own processes may run at the same time.
- Multiple Claude profiles are unsupported. If `CLAUDE_CONFIG_DIR` or `HOME` differs from the cached reading's
  settings, Claude reports `unknown` until a probe succeeds after the shared cooldown. See [Claude](README.md#claude).
- There is no local attacker planting FIFOs, rolling clocks back or crafting hostile JSON.
- Web dashboard: other sites in the user's browser may send requests to the local server (including via DNS
  rebinding). The server binds 127.0.0.1 only; checks `Host` against the allowed set; requires `X-QR-Token` and a
  same-origin `Origin` (when present) on every POST, PATCH and DELETE; accepts only `application/json` bodies up to
  64 KiB; sends no CORS headers; and sets CSP, `nosniff` and `no-store` on every response. Keep every check, with a
  positive and a negative test. Remote access is `tailscale serve` plus `[web] allowed_hosts`, never a public port.
- Bar: anything that can make the planner act on a wrong reading, or spend more than about $1 of credits, is
  material. README.md lists what is out of scope.

## Rules
- **Standard library only at runtime.** Python 3.15+. Dev tools (`pytest`, `ruff`) live in the `dev` extra.
- **Vendor numbers only.** Never estimate usage from local logs, token counts, transcripts or burn rates. If a
  vendor doesn't report a number, the answer is `unknown`. (Pace projects recorded vendor readings to the reset
  for advice only; it never stands in for a reading.)
- **Fail closed.** Validate every field you read. Missing or mistyped required fields, bad exits, timeouts and
  garbage output become `unknown` with a reason. Old data or a passed reset time is `stale`, never `ok`.
- **Reasons are safe.** Failure reasons use schema field names and positional indexes only, never
  vendor-controlled keys or values.
- **One JSON decoder.** Use `_validate.loads`, which rejects duplicate keys. Keep vendor precision through
  validation, and round only for display.
- **Only complete exchanges count.** A vendor command must exit cleanly with fully well-formed output. Reasons
  carry exit or error codes and the command to run by hand, never vendor stderr or error text.
- **Pure core, thin I/O.** Parsers take bytes or dicts plus `now` and return data. Keep sensor I/O at the
  adapter edge (`sensors/_proc.py` and the probe cache in `sensors/claude_probe.py`). Every subprocess has a
  timeout.
- **The planner is a pure rule.** `planner.plan()` takes reports, limits, free resets, running counts, `now` and
  the optional pace map, and reads nothing else. No LLM and no job-cost estimates; burn rate only through the
  pace rule below. When unsure, `hold` or `wait`. The rule in README.md ("Decision rule") and the code change
  together, with a test per branch.
- **No vendor credentials.** Never read or forward Claude.ai, ChatGPT or Google tokens, and never call vendor
  HTTP endpoints directly. Don't wrap `agy -p` or other commands that spend model quota; the only exception is
  the cached Claude probe (`claude -p`, enabled by default and configurable via `[claude] probe`).
- **Fixtures are real and scrubbed.** Capture vendor output into `tests/fixtures/<provider>/`, replacing
  account ids, emails, org names, tokens, host names and home paths with `<placeholders>`. Add a synthetic
  fixture for each failure shape you handle.
- **Tests required.** Every parser change is tested against fixtures; CLI tests stub the sensors (no vendor
  subprocesses). The JSON schema and exit codes are tested; changing them needs a `schema_version` bump and a
  README update.

- **Dashboard data is display-only, except the pace signal.** History, projections, the ledger and its prices
  never feed `plan()`, except the advisory pace (`pace.py`, read-only from the history; see "Pace" below).
  Settings change only through `overrides.json`, validated like `config.toml`, and every change is audited.
- **The store is shared.** Every SQLite write is one `BEGIN IMMEDIATE` transaction; schema changes are new
  forward-only entries in `store.MIGRATIONS`. Tests never write outside temp dirs (`agent` tests pass `--dir`
  and a fake `launchctl`).

## Pace (advisory forecast)
- `pace` is a rough least-squares projection of each window to its reset. It is advisory: it may add a `pace:`
  reason and reorder candidates that already pass every gate. It never changes `hold`, `veto` or `wait`, never
  produces `run` for a candidate the gates did not pass, never creates a wait or a hold, and never touches
  `stop_at`, the orchestrator floor or the credit veto.
- Missing or thin data means no pace: the plan is exactly what the gates and urgency give.
- Blocker test for any change to pace: a finding blocks only if (1) pace can turn a gated candidate or plan into
  `run`; (2) a pace failure crashes `plan`/`advise`, changes an exit code or schema, or writes, deletes or rewrites
  stored data; or (3) pace for one provider or window is applied to another. Everything else — a noisy slope, a
  late or missing flag, a reorder a better forecast would not make, a threshold that seems off — is a non-blocking
  note. Reviewers don't construct readings to make the slope wrong; it is known to be rough. Tag every finding
  a/b/c/d (real costly risk / low-impact / out-of-model / caused by complexity). After two regressions in one
  feature, revert it rather than patch again.

## Checks
```sh
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/pytest
```

## Merging
- Every change reaches `main` through a pull request; `main` requires the `test (3.15)` CI check.
- Each reviewer verdict is a pull request comment that states the reviewer's model and effort and the commit SHA it
  reviewed. Reviews cross models: the reviewer's model must differ from every model that wrote or fixed the branch.
- A pull request merges automatically, with a merge commit, once the latest verdict is APPROVE for the SHA that is
  still its head and CI is green. The orchestrator enables auto-merge bound to that SHA:
  `gh pr merge N --auto --merge --match-head-commit <reviewed-sha>`, so a newer head can't be merged instead.
- GitHub keeps auto-merge enabled when new commits are pushed. Before any push to a pull request with auto-merge on,
  disable it first (`gh pr merge N --disable-auto`). If the head changes anyway, the orchestrator disables it at once.
  Either way it stays off until a reviewer approves the new head.
- Only the owner and agents the orchestrator dispatches push to pull request branches. The orchestrator never enables
  auto-merge while an agent that may push to that pull request is still running, so no push can race the enable.
- Only pull requests whose issue is labelled `needs-human` wait for the user to merge; open those as drafts.
