# quota-router

`quota-router` reads the usage limits that AI coding plans report about themselves (Claude Code, Codex, Gemini
via Antigravity) and prints them in one normalized shape. An orchestrating agent, or a person, can then decide
which plan and model to use next, so paid quota and free resets get spent before they expire without starving
the orchestrator.

This release has the **sensors** only: `status` and `doctor`. The planner (`plan`, `log-job`, per-project
`.quota-router.toml` roles) is the next step; see [Roadmap](#roadmap).

Design rules:

- **Vendor numbers only.** Every percentage comes from the vendor's own report. Nothing is estimated from
  local logs, token counts or burn rates.
- **Fail closed.** A sensor that can't read fresh, well-formed data reports `unknown` with a reason, never a
  guessed number. Data older than `max_age_seconds` (default 15 minutes), or read before a window's reset time
  passed, is `stale`.
- **Standard library only** at runtime (Python 3.12+).

## Install

```sh
pipx install .            # or: pip install .
quota-router doctor       # check each sensor
quota-router status
```

Development:

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest && .venv/bin/ruff check . && .venv/bin/ruff format --check .
```

## Sensors

| Provider | Source | Needs |
| --- | --- | --- |
| `claude` | `rate_limits` from Claude Code's status line input, saved to `~/.claude/rate-limits.json` | the snippet below, `jq` |
| `codex` | `codex app-server`, JSON-RPC method `account/rateLimits/read` | Codex CLI signed in with ChatGPT |
| `gemini` | `agy usage --json` | Antigravity CLI (`agy`) signed in |

### Claude

Claude Code pipes a JSON object to the status line command on every refresh. For Claude.ai subscription logins
it includes `rate_limits` (`five_hour` and `seven_day`, each with `used_percentage` and `resets_at`). That is the
only place these numbers appear, so a status line snippet saves them to a file and the sensor reads the file.

Install [`contrib/claude-statusline-snippet.sh`](contrib/claude-statusline-snippet.sh) either as your whole
status line:

```json
"statusLine": {"type": "command", "command": "bash /path/to/claude-statusline-snippet.sh"}
```

or call it from your existing status line script after reading stdin:

```sh
input=$(cat)
printf '%s' "$input" | bash /path/to/claude-statusline-snippet.sh >/dev/null
```

The file only changes after a Claude Code API reply, so it goes `stale` while no session is active. The snippet
merges windows, drops windows whose reset has passed, and skips writes from idle sessions that repeat older
numbers (see the comments in the script).

The sensor never calls an Anthropic endpoint and never reads Claude.ai credentials: Anthropic's terms forbid
third-party tools from using or intermediating those credentials, so the status line is the supported route.

### Codex

The sensor starts `codex app-server`, sends `initialize`, the `initialized` notification and one
`account/rateLimits/read`, and closes stdin once the reply arrives (the server exits on EOF before answering, so
stdin stays open until then). The reply is typed (see `codex app-server generate-json-schema`): windows with
`usedPercent`, `windowDurationMins` and `resetsAt`, plus credits (`hasCredits`, `unlimited`, `balance`),
`planType`, `rateLimitReachedType`, `ordinaryUsageAllowed` and the count of available reset credits. All are
reported as given; the credit balance stays the vendor's decimal string. The account id is not read.

### Gemini (Antigravity)

The sensor runs `agy usage --json`, which spends no model quota. Its JSON is undocumented; the assumptions are
listed in [`sensors/gemini.py`](src/quota_router/sensors/gemini.py) and enforced, so a format change shows up as
`unknown`. Each model pool (`Gemini Models`, `Claude and GPT models`) has a weekly and a five-hour bucket with a
`remaining_fraction`; `used_percent` is `(1 - remaining_fraction) * 100`.

The sensor does not use `agy -p /credits`: it starts a model session, and an unconfirmed Google forum reply says
scripting `agy -p` is unsupported on consumer plans.

### Other sensors

[CodexBar](https://github.com/steipete/CodexBar) (`codexbar usage --format json`) reads Claude, Codex and
Antigravity usage too, and [aiuse](https://github.com/frdminc/aiuse) has a fail-closed JSON contract. Neither is
required; a CodexBar adapter may come later.

## Configuration

Optional, at `~/.config/quota-router/config.toml` (or `--config PATH`). Every key has a default; unknown keys are
an error.

```toml
max_age_seconds = 900            # older vendor data is stale

[claude]
rate_limits_file = "~/.claude/rate-limits.json"

[codex]
binary = "codex"                 # name on PATH, or an absolute path
timeout_seconds = 20

[gemini]
binary = "agy"
timeout_seconds = 20
```

Binaries are looked up on `PATH`, then in `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`.

## `quota-router status`

```
quota-router status [--json] [--provider claude|codex|gemini ...]
```

`--json` prints this document (`schema_version` 1). Fields are only added within a schema version; a removal or
change of meaning bumps it.

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-10T19:03:24Z",
  "providers": [
    {
      "provider": "codex",
      "status": "ok",
      "reason": null,
      "source": "codex app-server account/rateLimits/read",
      "observed_at": "2026-12-10T19:03:24Z",
      "windows": [
        {
          "name": "weekly",
          "group": "codex",
          "used_percent": 100.0,
          "resets_at": "2026-12-12T16:16:53Z",
          "window_minutes": 10080,
          "source": "codex app-server account/rateLimits/read",
          "observed_at": "2026-12-10T19:03:24Z"
        }
      ],
      "credits": {"has_credits": true, "unlimited": false, "balance": "1336.5136950000"},
      "details": {
        "plan_type": "pro",
        "rate_limit_reached_type": "rate_limit_reached",
        "spend_control_reached": false,
        "ordinary_usage_allowed": false,
        "reset_credits_available": 0
      }
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `status` | `ok`, `stale` (numbers kept, but too old or a window reset since) or `unknown` (no numbers) |
| `reason` | why the status is not `ok`; `null` when it is |
| `observed_at` | when the vendor produced the numbers (oldest window for Claude); `null` when unknown |
| `windows[].name` | `five_hour`, `seven_day`, `weekly`, or the vendor's name for an unrecognized window |
| `windows[].group` | the vendor's pool: Codex limit id, or Antigravity model group; `null` for Claude |
| `windows[].used_percent` | 0–100, as reported |
| `windows[].resets_at` | UTC ISO 8601, or `null` when the vendor reports none |
| `credits` | Codex pay-as-you-go credits as reported, or `null` |
| `details` | other vendor flags, typed as reported (`null` when the vendor omitted them) |

## `quota-router doctor`

Checks each sensor's prerequisites (binary present, file present and fresh, protocol handshake and a
well-formed reply) and prints a fix for each failure.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | `status`: every requested provider is `ok`. `doctor`: every check passed |
| 1 | `doctor`: at least one check failed |
| 2 | usage or configuration error |
| 3 | `status`: at least one requested provider is `stale` or `unknown` |

## Roadmap

- **PR 2, planner:** `quota-router plan` and `log-job`, with per-project `.quota-router.toml` roles (which models
  may do which work), a no-credits veto, an orchestrator floor and a free-reset inventory. The planner will be
  deterministic code over `sensors.collect()`.
- A CodexBar adapter as an alternative sensor.

## License

MIT
