# quota-router: rules for coding agents

`quota-router` reads AI coding plans' vendor-reported usage limits and plans which model to use next.
See README.md for the commands, sensors and JSON schema.

## Rules
- **Standard library only at runtime.** Python 3.12+. Dev tools (`pytest`, `ruff`) live in the `dev` extra.
- **Vendor numbers only.** Never estimate usage from local logs, token counts, transcripts or burn rates. If a
  vendor doesn't report a number, the answer is `unknown`.
- **Fail closed.** Validate every field you read. Missing or mistyped required fields, bad exits, timeouts and
  garbage output become `unknown` with a reason. Old data or a passed reset time is `stale`, never `ok`.
- **Only complete exchanges count.** A vendor command must exit cleanly with fully well-formed output. Reasons
  carry exit or error codes and the command to run by hand, never vendor stderr or error text.
- **Pure core, thin I/O.** Parsers take bytes or dicts plus `now` and return data. Only the adapter edge
  (`sensors/_proc.py`, the file read in `sensors/claude.py`, the probe cache in `sensors/claude_probe.py`)
  touches the system; every subprocess has a timeout.
- **The planner is a pure rule.** `planner.plan()` takes reports, limits, free resets, running counts and `now`
  and reads nothing else. No LLM, no burn-rate history, no job-cost estimates: when unsure, `hold` or `wait`.
  The rule in README.md ("Decision rule") and the code change together, with a test per branch.
- **No vendor credentials.** Never read or forward Claude.ai, ChatGPT or Google tokens, and never call vendor
  HTTP endpoints directly. Don't wrap `agy -p` or other commands that spend model quota; the only exception is
  the opt-in, cached Claude probe (`claude -p`, off by default).
- **Fixtures are real and scrubbed.** Capture vendor output into `tests/fixtures/<provider>/`, replacing
  account ids, emails, org names, tokens, host names and home paths with `<placeholders>`. Add a synthetic
  fixture for each failure shape you handle.
- **Tests required.** Every parser change is tested against fixtures; CLI tests stub the sensors (no vendor
  subprocesses). The JSON schema and exit codes are tested; changing them needs a `schema_version` bump and a
  README update.

## Checks
```sh
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/pytest
```
