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
  guessed number. Every window is checked on its own: one observed in the future, a repeated window, or a
  window with usage but no reset time makes the provider `unknown`. A window older than `max_age_seconds`
  (default 15 minutes), or read before its reset time passed, makes it `stale`. Freshness is re-checked after
  each vendor command returns. Any parser error, including ones not anticipated, becomes `unknown`.
- **Only complete exchanges count.** A vendor command must exit cleanly with well-formed output. Reasons give
  exit or error codes and the command to run by hand, never the vendor's own text.

`ok` means the vendor's numbers are fresh and well-formed. It does not by itself prove you are eligible for
included usage: also check the flags in `details` (for example Codex `ordinary_usage_allowed`, Claude
`is_using_overage`) and the `used_percent` of each window.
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
| `claude` | `rate_limits` from Claude Code's status line input, saved to `~/.claude/rate-limits.json`; optionally a headless probe | the snippet below and `jq`, or the probe |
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

The file only changes after a Claude Code API reply, so it goes `stale` while no session is active. Each
window carries its own `source_at`, the time of the API reply it came from. A refresh that carries one window
leaves the other window's time alone, and nothing is written when that time can't be read from the session
transcript. The reader requires a per-window `source_at`; a file without one (older snippets) is `unknown`.

The `claude` provider is `ok` only when both `five_hour` and `seven_day` are covered by fresh readings.
Otherwise it is `stale`, and `reason` names the missing windows.

#### Probe (opt-in)

Claude Code front ends that never run the status line command (the desktop app, SDK harnesses) leave the file
stale. For those, enable the probe in the config file:

```toml
[claude]
probe = true
```

The probe runs Claude Code itself, as a one-turn request with no tools:
`claude -p --model haiku --output-format stream-json --verbose --max-turns 1 --tools "" ... -- hi`. It then
reads the `rate_limit_event` from the output: `unifiedWindows.<five_hour|seven_day>` with `utilization` (0–1)
and `resetsAt`. The overage fields (`status`, `overageStatus`, `overageEnabled`, `isUsingOverage`,
`overageDisabledReason`) are reported under `details` as given. **Each probe spends a little Claude quota**
(one short Haiku turn). Its reading is cached in `$XDG_STATE_HOME/quota-router/claude-probe.json` (default
`~/.local/state/...`), and the cached reading is used while it is fresh.

Guards on spending:

- The probe runs only when the status line file isn't `ok`, or when you pass `quota-router status --refresh`.
- Every attempt, including failed ones, is recorded before launch under a non-blocking file lock. The next
  attempt waits `probe_min_interval_seconds` (default 900); `--refresh` waits at least 60 seconds. If another
  probe holds the lock, or the attempt can't be recorded, no probe runs.
- No probe runs while the last known reading shows a window at 100%, or overage in use, before its reset.
  A request then could draw purchased usage credits. Even so, if included usage runs out between readings
  and your account has usage credits enabled, one probe can draw on them.

When both sources have fresh readings, each window takes the higher reading. The billing flags from every
fresh source are merged (`is_using_overage` is true if any source says so), so a veto signal is never dropped.

**Credentials.** quota-router never reads, stores or sends any credential, and never calls an Anthropic
endpoint. The status line route only uses what Claude Code shows the status line. The probe runs the official
`claude` CLI, which authenticates itself. quota-router removes these variables from the probe's environment
so it can't bill an API key or a cloud account: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
`ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK` and `CLAUDE_CODE_USE_VERTEX`. It keeps
`CLAUDE_CODE_OAUTH_TOKEN`, because that is the subscription login (`claude setup-token`) and removing it would
break headless sign-in. It passes the variable through without reading it. Anthropic's terms forbid
third-party tools from using or intermediating Claude.ai credentials, which is why quota-router never
handles them itself.

### Codex

The sensor starts `codex app-server`, sends `initialize`, the `initialized` notification and one
`account/rateLimits/read`, and closes stdin once the reply arrives (the server exits on EOF before answering, so
stdin stays open until then). The reply is typed (see `codex app-server generate-json-schema`): windows with
`usedPercent`, `windowDurationMins` and `resetsAt`, plus credits (`hasCredits`, `unlimited`, `balance`),
`planType`, `rateLimitReachedType`, `ordinaryUsageAllowed` and the count of available reset credits. All are
reported as given; the credit balance stays the vendor's decimal string. The account id is not read.

Each bucket in `rateLimitsByLimitId` keeps its identity: its windows carry the limit id as `group`, and an
embedded `limitId` must match its key. The legacy `rateLimits` mirror must equal the bucket it names, and
credits and the top-level flags come from that bucket. Other buckets' limit flags appear as
`<limit id>.spend_control_reached` and `<limit id>.rate_limit_reached_type` in `details`. Any contradiction
is `unknown`. Every child process runs in its own process group, and the whole group is killed when the read
ends.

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
probe = false                    # opt-in headless probe (spends a little quota per run)
probe_model = "haiku"
probe_min_interval_seconds = 900 # reuse the cached probe reading while newer than this
binary = "claude"                # used by the probe
timeout_seconds = 60             # probe timeout
probe_state_file = "~/.local/state/quota-router/claude-probe.json"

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
quota-router status [--json] [--refresh] [--provider claude|codex|gemini ...]
```

`--refresh` runs a fresh Claude probe even when the cache or the status line file is recent (probe enabled
only; at most one attempt per 60 seconds).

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
| `status` | `ok`; `stale` (numbers kept, but a window is too old, has reset since, or is missing); `unknown` (no numbers) |
| `reason` | why the status is not `ok`; `null` when it is |
| `observed_at` | when the vendor produced the numbers (oldest window for Claude); `null` when unknown |
| `windows[].name` | `five_hour`, `seven_day`, `weekly`, or the vendor's name for an unrecognized window |
| `windows[].group` | the vendor's pool: Codex limit id, or Antigravity model group; `null` for Claude |
| `windows[].used_percent` | 0–100, as reported |
| `windows[].resets_at` | UTC ISO 8601, or `null` when the vendor reports none |
| `credits` | Codex pay-as-you-go credits as reported, or `null` |
| `details` (Claude probe) | `rate_limit_status`, `overage_status`, `overage_enabled`, `is_using_overage`, `overage_disabled_reason` |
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
