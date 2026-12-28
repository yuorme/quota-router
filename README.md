# quota-router

`quota-router` reads the usage limits that AI coding plans report about themselves (Claude Code, Codex, Gemini
via Antigravity) and prints them in one normalized shape. An orchestrating agent, or a person, can then decide
which plan and model to use next, so paid quota and free resets get spent before they expire without starving
the orchestrator.

Commands: the **sensors** (`status`, `doctor`) read the vendors' numbers, and the **planner** (`plan`,
`log-job`, `jobs`, `free-resets`) picks a model for a job from per-project roles in `.quota-router.toml`; see
[Planner](#planner). `advise` says which windows are on course to run out early or leave quota unused, and how
to move work between models; see [Pace](#pace-advisory). The **dashboard** (`record`, `web`, `agent`, `ledger`) keeps a usage history and a cost
ledger and shows them on a local web page; see [Web dashboard](#web-dashboard).

Design rules:

- **Vendor numbers only.** Every percentage comes from the vendor's own report. Nothing is estimated from
  local logs, token counts or burn rates. The advisory [pace](#pace-advisory) projects recorded vendor readings
  to the window's reset; it never stands in for a reading and never gates a job.
- **Fail closed.** A sensor that can't read fresh, well-formed data reports `unknown` with a reason, never a
  guessed number. Every window is checked on its own: one observed in the future, a repeated window, or a
  window with usage but no reset time makes the provider `unknown`. The reset-time rule has one exception for
  [Gemini’s `5h` bucket below 5% usage](#gemini-antigravity). A window older than `max_age_seconds`
  (default 15 minutes), or read before its reset time passed, makes it `stale`. Freshness is re-checked after
  each vendor command returns. Any parser error, including ones not anticipated, becomes `unknown`.
- **Only complete exchanges count.** A vendor command must exit cleanly with well-formed output. Reasons give
  exit or error codes and the command to run by hand, never the vendor's own text.

`ok` means the vendor's numbers are fresh and well-formed. It does not by itself prove you are eligible for
included usage: also check the flags in `details` (for example Codex `ordinary_usage_allowed`, Claude
`is_using_overage`) and the `used_percent` of each window.
- **Standard library only** at runtime (Python 3.15+).

## Threat model

- quota-router runs on your own machine, as you.
- Vendor CLIs are trusted, but they may return malformed, partial or contradictory data. All of that fails
  closed.
- Several `quota-router` calls from your own processes may run at the same time.
- There is no local attacker. Nobody plants FIFOs, rolls the clock back or crafts hostile JSON.
- A bug is material if it could make the planner act on a wrong reading or spend more than about $1 of credits.

The web dashboard adds one more party: **other web sites open in your browser** can send requests to the local
server, and DNS rebinding can point a foreign name at 127.0.0.1. So the server:

- binds `127.0.0.1` only; remote access goes through `tailscale serve`, never a public port, and there is no login
  system of its own;
- answers only requests whose `Host` is `127.0.0.1:<port>`, `localhost:<port>` or a `[web] allowed_hosts` entry
  (otherwise 421);
- requires, on every mutation (POST, PATCH, DELETE), the `X-QR-Token` header equal to a random token generated at
  start (403 otherwise). The token is written into the page as `<meta name="qr-token">` and, once the port is
  bound, saved with mode 0600 as `web-token` in the state directory (`--demo` keeps it in memory only);
- refuses a mutation whose `Origin`, when present, isn't the request's own scheme and host (403);
- accepts only a complete JSON object body (`Content-Type: application/json`, else 415; `{}` when there is nothing
  to send; empty, short or non-object bodies give 400) of at most 64 KiB (else 413);
- refuses absolute-form request targets such as `GET http://host/path` (400);
- sends no CORS headers, so other origins can't read its answers, and sends
  `Content-Security-Policy: default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:;
  frame-ancestors 'none'`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and
  `Cache-Control: no-store` on every response, error replies included.

Anyone who can reach an allowed host (for example every device on your tailnet) can read the page, and can change
settings once they load the page and its token. Share the tailnet accordingly.

Out of scope, given that model:

- quota-router vetoes probes on known exhaustion. A probe can draw on extra usage if there is no known veto.
- `--refresh` keeps its 60-second floor. It is an explicit user action.
- Codex output after a complete reply is not drained or checked.
- A FIFO at the config path can block the command.
- A reset that passed moments before a reading is used is not a wrong reading: a reset can only lower real
  usage. This covers a window that expires during collection or planning. In particular, `plan` decides at the
  time `collect_at()` read the clock, even if it then waits for the job-log lock.
- Precision beyond the range of a float (for example a remaining fraction like 0.99999999999999999) is out
  of scope.
- A Codex server that is killed after both complete replies counts as our own deliberate stop.

## Install

```sh
pipx install .            # or: pip install .
quota-router doctor       # check each sensor
quota-router status
```

**Upgrading.** A new version may migrate the history database the first time any command opens it (the `record`
agent does within 10 minutes), and a `web` server still running the old version then fails its requests. After
upgrading, restart the agents with `quota-router agent install` (or restart `quota-router web` yourself).

Remove `rate_limits_file` from `[claude]` in your config if present. The retired key produces a configuration
error (exit 2). If you installed the former status line snippet in Claude Code, remove its invocation from
your status line configuration or script.

Development:

```sh
python3.15 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest && .venv/bin/ruff check . && .venv/bin/ruff format --check .
```

## Sensors

`status`, `record`, `plan`, `advise` and dashboard refreshes read the requested providers concurrently.
Each sensor keeps its own timeout. Once all reads finish, the collector checks every report against the
same time and returns them in the order below. If you press Ctrl-C during collection, the command waits
for active sensors to finish or time out. A running Claude probe can still update its cache.

| Provider | Source | Needs |
| --- | --- | --- |
| `claude` | `rate_limit_event` from a cached headless `claude -p` probe | Claude Code CLI signed in with a Claude.ai subscription |
| `codex` | `codex app-server`, JSON-RPC method `account/rateLimits/read` | Codex CLI signed in with ChatGPT |
| `gemini` | `agy usage --json` | Antigravity CLI (`agy`) signed in |

### Claude

The Claude sensor uses a headless Claude Code probe by default. To disable it and report Claude as `unknown`,
set this in the config file:

```toml
[claude]
probe = false
```

The probe runs Claude Code itself, as a one-turn request with no tools:
`claude -p --model haiku --output-format stream-json --verbose --max-turns 1 --tools "" ... -- hi`. It then
reads the `rate_limit_event` from the output: `unifiedWindows.<five_hour|seven_day>` with `utilization` (0–1)
and `resetsAt`. Every `rate_limit_event` in the stream must be well-formed. A malformed or empty event makes
the probe reading `unknown`. The last event supplies the windows and overage fields, with `is_using_overage`
set to `true` if any event reported it.

A complete, fresh reading includes both `five_hour` and `seven_day`. A missing required window, an expired
reset on any reported window, or a reading older than `max_age_seconds` makes the result `stale`.

**Cost.** Each probe spends Claude quota for one short Haiku turn by default. When included usage is
exhausted and extra usage is enabled, Claude can bill the turn as extra usage.

Guards on spending:

- The sensor reuses a complete, fresh cached reading unless you pass `quota-router status --refresh`.
- The decision is made under a non-blocking file lock. Inside it, the cache, its billing state and the
  attempt record are re-read, and the attempt is recorded before launch. The next attempt waits
  `probe_min_interval_seconds` (default 900). With `--refresh`, it waits at least 60 seconds. If another
  probe holds the lock, the attempt record is unreadable or in the future, or the attempt can't be recorded,
  no probe runs.
- A matching cached reading, even when stale, vetoes a probe while any window at 100% awaits its reset. If the
  reading reports overage, the veto lasts until the last exhausted window resets, or the last reported
  window resets if none were at 100%.

The Claude probe uses one cache at `probe_state_file`, with a sibling lock and attempt record. Multiple
Claude profiles are unsupported. If `CLAUDE_CONFIG_DIR` or `HOME` differs from the settings used for the
cached reading, Claude reports `unknown` until a probe succeeds after the shared cooldown. The cache
stores a fingerprint of the raw settings alongside the observation time, windows and billing flags, with
mode 0600.
An empty `CLAUDE_CONFIG_DIR` shares the unset fingerprint. The first read after upgrading starts with an
empty cache. If a probe fails, the sensor can restore a matching prior reading. If a successful probe cannot
save its result, later reads wait for a usable reading.

A failed probe's reason gives the exit code and ``run `claude -p hi` to see details``. One case is recognised:
when the probe's stream is well-formed, ends in an error result, and an `assistant` message carries Claude Code's
structured code `error: "authentication_failed"`, the reason is
``Claude sign-in expired or missing; run `claude auth login` ``. Claude's own error text is never shown. The
attempt record keeps a fixed `signin` code and the environment fingerprint, so calls skipped by the cooldown add
`last probe failed:` and that reason until a probe succeeds or fails another way. A code recorded under a
different `CLAUDE_CONFIG_DIR` or `HOME`, an unknown code, or a record without one adds nothing. The code never
changes the status, the cooldown or the veto.

**Credentials.** The official `claude` CLI handles its own stored login and contacts Anthropic. quota-router
passes an environment limited to `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`, `LC_*`, `TERM`,
`TMPDIR`, `XDG_*` and `CLAUDE_CONFIG_DIR`. This keeps API keys, auth tokens, base URLs, and Bedrock, Vertex
and Foundry settings out of the probe environment.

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
`remaining_fraction`; `used_percent` is `(1 - remaining_fraction) * 100`. A pool missing either bucket makes
the whole reading `unknown`, because the missing bucket could be the exhausted one.

`agy` omits `reset_time` from a five-hour bucket that is barely used (observed 2026-12-11 at 0.37% and 1.0% used,
with the weekly bucket carrying one). Everywhere else a window with usage and no reset time makes the reading
`unknown`. For Gemini only, a five-hour window below 5% used (`GEMINI_IDLE_FIVE_HOUR_PERCENT` in `model.py`) is
kept with `resets_at: null`; it is shown as `-` for the reset, gets no pace, and the weekly window still gates. At
5% or more, a five-hour bucket without a reset time is `unknown` as before, and so is a weekly bucket with usage
and no reset time.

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
probe = true                     # headless probe (spends a little quota per run)
probe_model = "haiku"
probe_min_interval_seconds = 900 # minimum time between ordinary probe attempts
binary = "claude"
timeout_seconds = 60             # probe timeout
probe_state_file = "~/.local/state/quota-router/claude-probe.json"

[codex]
binary = "codex"                 # name on PATH, or an absolute path
timeout_seconds = 20

[gemini]
binary = "agy"
timeout_seconds = 20
```

Binaries are looked up on `PATH`, then in `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`. The
planner's `[providers.<name>]` tables are described under [Provider limits](#provider-limits-user-config), and the
`[web]` and `[prices]` tables under [Web dashboard](#web-dashboard), and `[pace]` under [Pace](#pace-advisory).
`overrides.json` beside the config file is layered on top of it; see [Overrides](#overrides).

## `quota-router status`

```
quota-router status [--json] [--refresh] [--provider claude|codex|gemini ...]
```

With the probe enabled, `--refresh` requests a fresh Claude probe even when the cache is recent. The billing
veto and 60-second minimum between attempts still apply.

`--json` prints this document (`schema_version` 1). Fields are only added within a schema version; a removal,
rename or change of meaning bumps it. Each command's document has its own version: `status` is at version 1,
`plan` at version 4 (see [`quota-router plan`](#quota-router-plan)) and `advise` at version 1 (see
[`quota-router advise`](#quota-router-advise)). None is released until the first tag.

The text output (not `--json`) also prints the free-reset inventory, a pace line per provider (see
[Pace](#pace-advisory); none when `[pace] enabled = false`) and, inside a project, each role's plan.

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
| `observed_at` | when the vendor produced the numbers or the probe read them; `null` when unknown |
| `windows[].name` | `five_hour`, `seven_day`, `weekly`, or the vendor's name for an unrecognized window |
| `windows[].group` | the vendor's pool: Codex limit id, or Antigravity model group; `null` for Claude |
| `windows[].used_percent` | 0–100, as reported |
| `windows[].resets_at` | UTC ISO 8601, or `null` when the vendor reports none |
| `credits` | Codex pay-as-you-go credits as reported, or `null` |
| `details` (Claude probe) | `rate_limit_status`, `overage_status`, `overage_enabled`, `is_using_overage`, `overage_disabled_reason` |
| `details` | other vendor flags, typed as reported (`null` when the vendor omitted them) |

## `quota-router doctor`

Checks each sensor's binary and rate-limit reading and prints a fix for each failure. For Claude it uses the
same probe and cache as `status`, with the same spending guards.

## Planner

The planner answers one question deterministically: **for this job, which provider, model and effort should run
it now, or when should it wait?** It spends quota you already pay for (and free resets) before it expires, never
spends purchased credits unless you opt in, and keeps a floor for the orchestrator. It is plain code over the
sensor readings: no LLM and no estimate of what a job will cost. The one use of burn rate is the advisory
[pace](#pace-advisory), which can only reorder candidates that already pass every gate.

### Provider limits (user config)

Add a `[providers.<name>]` table to `~/.config/quota-router/config.toml` for each provider you want to limit; see
[`examples/config.toml`](examples/config.toml). Window names are the WINDOW column of `status` (Claude reports
`five_hour` and `seven_day`; Codex and Gemini `weekly` and, when active, `five_hour`).

```toml
[providers.claude]
stop_at = { five_hour = 90, seven_day = { per_day = 13, max = 99 } }  # fixed number, or daily schedule on Claude seven_day
orchestrator = true                            # the orchestrator runs on this provider
orchestrator_floor = { window = "five_hour", reserve = 20 }   # jobs stop at 100 - 20 = 80%
allow_credits = false                          # the default
max_concurrent = 2                             # running jobs, from the job log
```

| Key | Default | Meaning |
| --- | --- | --- |
| `stop_at` | 95 for `five_hour`, 99 for `weekly` and `seven_day`, 100 for any other window | a window at or above its current limit blocks new jobs. A fixed limit above 100 disables the gate (only useful with `allow_credits`). A window you set here must be in the reading, or the provider holds. Defaults apply only to windows present. `providers.claude.stop_at.seven_day` also accepts a daily schedule `{ per_day = N, max = M }` (`0 < per_day <= 100`, `0 < max <= 100`, default `max = 99`). The table form is a configuration error anywhere else |
| `orchestrator` | `false` | marks the provider the orchestrator runs on; at most one provider |
| `orchestrator_floor` | none | needs `orchestrator = true`; jobs wait once `window` is at or above `100 - reserve`; `0 <= reserve < 100` |
| `allow_credits` | `false` | `true` lifts the credit veto |
| `max_concurrent` | none | jobs that may run at once on the provider |

**Daily-step schedule (`providers.claude.stop_at.seven_day`).** When `seven_day` is a table
`{ per_day = 13, max = 99 }`, today's effective limit is `min(max, per_day × day)`, where `day` is the 1-based day
of the 7-day window counted from `window_start = resets_at − 7 days`: `day = floor((now − window_start) / 24h) + 1`,
clamped to `1..7`. It steps once per 24 hours so day 1 allows `per_day` (not 0), and caps at `max`.

Worked example (`per_day = 13, max = 99`):

| Day | Elapsed from `resets_at − 7d` | Effective `stop_at` | `wait_until` when reached |
| --- | --- | --- | --- |
| 1 | 0h – <24h | 13% | day 2 boundary (`window_start + 1d`) |
| 2 | 24h – <48h | 26% | day 3 boundary (`window_start + 2d`) |
| 3 | 48h – <72h | 39% | day 4 boundary (`window_start + 3d`) |
| 4 | 72h – <96h | 52% | day 5 boundary (`window_start + 4d`) |
| 5 | 96h – <120h | 65% | day 6 boundary (`window_start + 5d`) |
| 6 | 120h – <144h | 78% | day 7 boundary (`window_start + 6d`) |
| 7 | 144h – <168h | 91% | `resets_at` |

At 80% usage on day 2, the planner reports “limit rises to 39% at …” and sets `wait_until` to the start of
day 3. Recheck then. At the same usage, the candidate still waits because 80% exceeds 39%.

If `per_day × day` reaches `max` before day 7 (for example `per_day = 20, max = 99` on day 5), the limit does not
rise on later days, so `wait_until` is `resets_at`. A missing, stale or past `resets_at` holds as usual — never
guesses a day. `status`, `plan --json` (`considered[].stop_at`) and the dashboard show today's effective limit and
the schedule; an override in `overrides.json` or the dashboard replaces the schedule with a fixed number until cleared.

Numbers must be finite: `nan` and `inf` are configuration errors (exit 2), as everywhere in the config.

### Roles (project config)

A repository declares its roles in `.quota-router.toml`, found by walking up from the working directory (or
`--project PATH`). Each role lists candidates with optional fallback tiers. Role names are free-form. See
[`examples/.quota-router.toml`](examples/.quota-router.toml).

```toml
[roles.reviewer]
exclude_authors = true     # honor `plan --exclude MODEL` (otherwise --exclude is ignored, with a note)
allow_wait = true          # without it, a role that can't start now gets `hold` rather than `wait`
candidates = [
  { provider = "codex", model = "gpt-6.2-sol", effort = "high", group = "codex" },
  { provider = "gemini", model = "gemini-4-neon", effort = "high", group = "Gemini Models" },
  { provider = "claude", model = "opus", effort = "high", tier = 2 },
]
```

Every role needs at least one candidate: an empty `candidates` list is a configuration error (exit 2).

`tier` is a positive integer (default `1`). The lowest numbered tier with a runnable candidate wins.
In this example Claude can run only if neither Codex nor Gemini can start now, even if Claude is cold.
Tier numbers can have gaps. Within a tier, pace ranks first, then urgency, then list order.

`group` names the vendor pool whose windows limit the candidate (the GROUP column of `status`). When a
provider's reading names any pool (Codex and Gemini always do; Claude doesn't), every non-excluded candidate for
that provider must name one, or `plan` exits 2 naming the file and key. So a candidate without `group` is never
judged on a pool's windows, not even when the reading holds a single pool that may be the wrong one. With `group` set,
only that pool's windows count, for both the gates and urgency; a pool missing from the reading is a **hold**.
**Mapping models to pools is your responsibility**: quota-router can't check which pool a vendor charges a model
to. Model names are passed through as written; `--exclude` matches them case-insensitively.

### Free resets

A free reset is one extra full window of a provider's weekly quota, usable before it expires. No vendor reports
them, so you keep an inventory at `~/.config/quota-router/free-resets.toml`:

```sh
quota-router free-resets add --provider claude --expires 2026-12-15T00:00:00Z --note "promo"
quota-router free-resets list [--json]
quota-router free-resets use --provider claude   # after resetting in the vendor's UI; removes the soonest-expiring
```

### Decision rule

Inputs: the sensor reports, the provider limits, the free-reset inventory, the role's candidates, the
`--exclude` models, the count of running jobs per provider (from the job log), the current time and the
advisory [pace](#pace-advisory) of each window (read-only from the history; none when it is missing or thin).

`plan` reads the sensors with `collect_at()`, which takes one clock reading after every sensor has returned and
finalizes every reading against it; that reading is the decision time. The free-reset inventory and the job log
are read after it, so a reading that expired or a job that started while the sensors ran is counted.

Reasons follow the threat model: windows are named by position and normalized name (`windows[0] weekly`), never
by vendor group names, unrecognized window names or bucket ids (`status` shows those in its table).

The credit veto, `stop_at`, orchestrator floor and hot and cold pace boundaries count values within
`1e-9` percentage points as equal. This covers floating-point rounding and can block a job slightly early.
For example, 80% remaining reaches a 20% stop, and 33.4% used reaches the floor for a 66.6% reserve.

1. Drop excluded models. Then, for each remaining candidate, in this order:
   - **hold** if the provider's report is not `ok` (`unknown` or `stale`); if the reading names any pool and the
     candidate names none; if it has no windows (in the candidate's `group`); if any window's reset time has
     already passed (the reading predates the reset); or if a window named in `stop_at` or `orchestrator_floor`
     is not in the reading. Nothing is guessed.
   - **veto** unless `allow_credits`: a window at 100%, or the vendor reports drawing on credits (Codex
     `ordinary_usage_allowed = false`, or `spend_control_reached = true` on any bucket, or Claude's
     `is_using_overage = true`).
   - **hold** unless `allow_credits`, for Codex when `ordinary_usage_allowed` is missing or null: Codex runs
     only when the vendor says included usage is allowed.
   - **wait** when any window reaches its `stop_at` (today's effective limit for a daily schedule) or the
     `orchestrator_floor` window reaches `100 - reserve`. Recheck fixed stops and floors at `resets_at`.
     Recheck a daily schedule when its limit next rises, or at `resets_at` on day 7 or once capped at `max`.
     With several blocking windows, `wait_until` is the latest of their next check times. A blocking window
     without a reset time, or any scheduled window without a reset time, causes a **hold**.
   - **wait** with no time when `max_concurrent` jobs are running (re-plan when one ends), even if a window
     also blocks: the running job can outlast the reset. The reset times stay in the reasons.
   - otherwise the candidate can run now.
2. Choose the lowest **tier** with a candidate that can run now. Within that tier, group the runnable
   candidates by **pace**. Rank **cold** first, then **on pace** or no pace,
   then **hot**. A candidate's pace comes from its own windows only (its provider and `group`, at the
   reading's reset time). It is hot if any window is hot, cold if a weekly window is cold, on pace otherwise.
   Without a paced window it has no pace.

   Within each group pick the highest **urgency**, the quota that would expire unused per hour if work stopped.
   - Weekly window: the candidate's `weekly` or `seven_day` window with a reset time (the fullest one if
     several).
   - Counted free resets: the provider's resets that expire after now and strictly before the weekly reset.
     Resets expiring at or after the weekly reset are not counted.
   - Deadlines: each counted free-reset expiry, and the weekly reset.
   - At each deadline `d`, the quota that expires unused if nothing more runs: 100 × (counted free resets
     expiring at or before `d`), plus (100 − weekly used) when `d` is the weekly reset.
   - Each deadline scores that quota / hours from now to `d`; `urgency` is the highest score.

   Scoring each deadline separately keeps a later free reset from inflating an earlier deadline: Claude with
   30 weekly points left until +6 h and free resets expiring at +1 h and +5 h scores max(100/1, 200/5, 230/6) =
   100 per hour, so 90 Codex points expiring at +30 min (180 per hour) go first.

   Ties keep the role's candidate order. A candidate without a weekly window (or whose weekly window has no reset
   time) has no urgency and ranks after every candidate that has one, in candidate order.

   If every runnable candidate in that tier is hot, the winner still runs. Its reason advises slowing down
   and names the hot windows. It omits the usual reminder about quota expiring unused, even if another window is cold.
   `plan --json` keeps the urgency score and all paced windows. Pace never changes steps 1 and 3.
3. If none can run now: **hold** if any candidate holds; otherwise **wait** until the earliest `wait_until` among
   the waiting candidates (no time if any of them waits for a running job to end); otherwise every candidate was
   vetoed: **veto**. A role whose candidates are all excluded is a **hold**. A role without
   `allow_wait = true` turns a `wait` into a **hold** whose reason says when to re-plan.

**Worked example.** Suppose Codex, Gemini and Claude all have tier 1, in that order, with no pace data.
Codex's weekly window is 55% used and resets in 45 hours, so its deadline scores 45 / 45 = 1.0 point per hour.
Gemini's is 20% used and resets in 80 hours, scoring 80 / 80 = 1.0. Claude's `seven_day` is 40% used
and resets in 100 hours. One Claude free reset expires in 60 hours, before the weekly reset, so it counts.
Claude's deadlines score
100 / 60 ≈ 1.67 at the free-reset expiry and (100 + 60) / 100 = 1.6 at the weekly reset, so its urgency is 1.67
and Claude runs. Without the free reset Claude's urgency would be 60 / 100 = 0.6, and Codex and Gemini tie at
1.0, so Codex (first in the role's order) would run. With Claude in tier 2 as in the example config above,
Codex wins even with the Claude free reset.

### `quota-router plan`

```
quota-router plan --role NAME [--exclude MODEL]... [--json] [--project PATH]
```

Prints one assignment. With `--json` (`schema_version` 4):

```json
{
  "schema_version": 4,
  "generated_at": "2026-12-10T22:53:14Z",
  "role": "reviewer",
  "decision": "hold",
  "provider": null, "model": null, "effort": null, "wait_until": null,
  "next_check_at": "2026-12-14T06:40:50Z",
  "reasons": ["claude/opus: claude is stale: old"],
  "considered": [
    {"provider": "codex", "model": "gpt-6.2-sol", "effort": "high", "group": "codex", "tier": 1, "decision": "veto",
     "wait_until": null, "urgency": null, "pace": null,
     "reasons": ["windows[0] weekly at 100%: further use draws on credits",
                 "vendor reports ordinary_usage_allowed = false (credits only)"]},
    {"provider": "gemini", "model": "gemini-4-neon", "effort": "high", "group": "Gemini Models",
     "tier": 1, "decision": "wait", "wait_until": "2026-12-14T06:40:50Z", "urgency": null,
     "reasons": ["windows[0] weekly at 99.92% >= stop_at 99% until 2026-12-14T06:40:50Z"],
     "pace": {"state": "hot", "windows": [
       {"window": "weekly", "group": "Gemini Models", "state": "hot", "used_percent": 99.92, "projected": 121.46,
        "target": 99.0, "free_resets": 0, "per_hour": 0.27, "hours_early": 79.79, "points_unused": null,
        "readings": 61, "basis_hours": 84.0}]}},
    {"provider": "claude", "model": "opus", "effort": "high", "group": null, "tier": 2, "decision": "hold",
     "wait_until": null, "urgency": null, "pace": null, "reasons": ["claude is stale: old"]}
  ]
}
```

`decision` is `run`, `wait`, `hold` or `veto`. Only `run` sets `provider`, `model` and `effort`. Only `wait` sets
`wait_until`, which can still be `null` when a running job must end.

Both text and JSON show `next_check_at` for every decision. It is the earliest non-null
`considered[].wait_until` across all tiers, in UTC, or `null` if no candidate has a timed wait.
Use it to schedule a fresh plan. In the `hold` above, check again at Gemini's reset even though Claude's
reading is stale. A `veto` has no waiting candidates, so `next_check_at` is `null`. A `run` can still
report another candidate's reset, and a `wait` can report it even when a running job leaves `wait_until` null.

`considered` lists every candidate in project order with its `tier`, `decision` and reasons. The winner gets
`run`. Other runnable candidates get `outranked`, with both tiers named when an earlier tier wins. The remaining
decisions are `wait`, `hold`, `veto` and `excluded`. For runnable candidates, `urgency` gives the highest
deadline score (`per_hour`) and the quota expiring by that `deadline` (`at_risk`).

`pace` is `null` or contains the candidate's `state` (`hot`, `cold` or `on_pace`) and each paced window
(as in [`advise --json`](#quota-router-advise)). It is shown for any candidate with an `ok` reading, but only
runnable candidates within a tier compete on pace. A hot start includes the optional `confidence_note` on
its window even when a gate blocks the candidate. When a daily-step `stop_at` schedule is active for a candidate,
`considered[].stop_at` reports each scheduled window's `effective` limit, `per_day`, `max`, `day`, `days` and
`label` (omitted when `stop_at` is a plain number).

Schema versions of the `plan` document: version 2 replaced version 1's `urgency.budget` (the weekly remainder
plus 100 per counted free reset) with `urgency.at_risk` (the quota expiring unused by the highest-scoring
deadline). Version 2's `deadline` and `per_hour` describe that highest-scoring deadline, where version 1 used
the earliest one. Version 3 added `considered[].pace`, and pace may change which runnable candidate is chosen.
Version 4 adds `considered[].tier` and `next_check_at`, and ranks runnable candidates by tier before pace and urgency.

Inside a project, `status` also prints the free-reset inventory, the pace line of each provider and each role's
candidates with their current decision. `status --json` is unchanged.

### Pace (advisory)

Unused quota that expires is a loss, just like running out early. Pace says when a window's spend is far too
high or too low for the time left before its reset. It is **advisory**: it may reorder candidates that already
pass every gate and add a `pace` reason, and `advise` turns it into suggestions. It never holds, vetoes or makes
a candidate wait, never runs a candidate the gates did not pass, and never changes `stop_at`, the orchestrator
floor or the credit veto.

For every `weekly`, `seven_day` and `five_hour` window of an `ok` reading, pace reads the history that
`quota-router record` keeps (read-only: it never creates, migrates or writes the database) and fits the same
least-squares line as the dashboard's projection, **unclamped**, over the readings of the current window since
its last reset: the latest run of readings whose reset time exactly matches the live window's. A free reset
can end a week before a drop in usage is recorded. A corrected reset time also starts a new run. Then:

- `projected` = the live used% + slope × hours until the reset, but never below the live used% (usage never
  falls within a window, so a window already at its target is never cold);
- `target` = the window's `stop_at` (for a daily-step schedule, its end-of-window limit `min(max, per_day × 7)`,
  such as 91% for `per_day = 13, max = 99`; or `100 - reserve` when the orchestrator floor on that window is lower),
  plus 100 for each free reset expiring after now and before that reset (weekly windows only, counted as
  urgency counts them);
- **hot** when `projected >= target + margin`: "reached ~X h early", the hours before the reset at which the
  window reaches its target at this pace;
- **cold** when `projected <= target - margin`: "~Y pts unused", that is `target - projected`;
- **on pace** otherwise.

Pace needs at least 3 distinct recorded readings of the current window. They normally must span `min_hours`
(12 h for weekly windows, 1 h for five-hour windows). The dashboard's 30-minute minimum does not apply.

**Weekly hot starts.** When readings span less than `min_hours`, a `weekly` or `seven_day` window can give a
**low confidence** hot warning. The readings must span at least 1 h within the week ending at the live reset.
The fitted projection must reach `target + margin`, and the live used% must reach
`(target + margin) × fraction of the week elapsed`. This second check keeps a short burst in a quiet week
from triggering the warning. The projection still uses the fitted slope. Cold and on-pace forecasts and all
five-hour forecasts require the full configured span.

**Thin data means no pace.** With too few readings, insufficient span, no usable slope or a missing,
incompatible or unreadable history database, the plan follows the gates, tiers, urgency and list order.

```toml
[pace]
enabled = true                              # false: no pace anywhere, and no history read
margin_points = 15                          # finite, at least 0
min_hours = { weekly = 12, five_hour = 1 }  # normal span in hours, weekly also covers seven_day
```

**Worked examples** (a seven-day window with `stop_at` 99 and the default margin of 15):

- 30% used 13 h into the week, with readings rising from 0% to 30% over 11.7 h. The fit projects
  30 + (30 / 11.7) × 155 ≈ 427%. After 13 h the hot threshold is (99 + 15) × 13 / 168 ≈ 8.8% used.
  Both checks pass, so the window is **hot** with low confidence.
- 40% used 3 days in (72 h), 96 h to the reset: slope 40 / 72 = 0.556 pts/h, projected 40 + 0.556 × 96 = 93%.
  The target is 99 and 93 is within 15 points of it: **on pace**.
- 60% used 3 days in: slope 0.833 pts/h, projected 60 + 0.833 × 96 = **140%**, at least 99 + 15: **hot**. The
  window reaches 99% after (99 − 60) / 0.833 = 46.8 h, about **49 h before** the reset.
- 10% used 4 days in (96 h), 72 h to the reset, and one free reset expiring before it: slope 10 / 96, projected
  10 + 0.104 × 72 = 17.5%. The target is 99 + 100 = 199, so **cold**, with 199 − 17.5 ≈ **182 points** unused.

### `quota-router advise`

```
quota-router advise [--json] [--project PATH]
```

Reads every sensor (as `status` does), then prints each window's pace: used, projected at the reset, target,
state, slope, the reset, and the hours early or points unused (or why there is no pace). Inside a project (the
nearest `.quota-router.toml`, or `--project`), it adds **suggestions** from each role's plan:

- a role whose first candidate that can run now is **hot**, and that lists a **cold** or **on-pace** candidate
  that can run now (cold first, then the role's order): "route `<role>` to `<provider/model>` until the next
  reset";
- a hot first candidate without such an alternative (a candidate without pace doesn't count): a warning;
- a candidate whose pool is **cold** and that no role lists first: "promote `<provider/model>` in role `<R>`",
  for each role listing it.

`advise` always exits 0; a usage or configuration error (including the project, a candidate missing a required
`group` as in `plan`, the free-reset inventory and the job log) exits 2. With `--json` (`schema_version` 1):

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-10T19:03:24Z",
  "enabled": true,
  "margin_points": 15.0,
  "note": null,
  "project": "/path/to/.quota-router.toml",
  "windows": [
    {"provider": "claude", "group": null, "window": "seven_day", "used_percent": 60.0,
     "resets_at": "2026-12-14T19:03:24Z", "note": null, "state": "hot", "projected": 140.0, "target": 99.0,
     "free_resets": 0, "per_hour": 0.8333, "hours_early": 49.2, "points_unused": null, "readings": 13,
     "basis_hours": 72.0}
  ],
  "suggestions": [
    {"kind": "route", "role": "reviewer", "candidate": "claude/opus", "to": "codex/gpt-6.2-sol",
     "text": "route reviewer to codex/gpt-6.2-sol until the next reset: at this pace claude hits its seven_day stop ~49h before the reset (codex/gpt-6.2-sol is cold)"}
  ]
}
```

`note` says why no window has pace (pace disabled, no history, an unreadable history). A window's `note`
is `null` when it has pace. Otherwise it explains why `state` and the forecast numbers are `null`.
Only hot starts include the optional `confidence_note` field. Suggestions based on that forecast repeat
the qualifier in `text`. `kind` is `route`, `promote` or `warning`. `to` is set for `route` only.

Speaking in jobs ("≈ N jobs") from the ledger's median `quota_delta` is not implemented yet; suggestions speak in
points and hold until the next reset.

### Job log

```sh
id=$(quota-router log-job start --provider codex --model gpt-6.2-sol --role coder)   # prints the job id
quota-router log-job end "$id" --tokens 182000
quota-router jobs [--json]
```

`start` records the provider's window percentages at that moment and `end` records them again with the change in
each window (`null` when the window reset in between). The log is JSONL at
`$XDG_STATE_HOME/quota-router/jobs.jsonl` (default `~/.local/state/quota-router/jobs.jsonl`). It is
informational: the planner uses it only to count running jobs (a `start` with no `end`, started within the last
24 hours) against `max_concurrent`. A malformed log line, including invalid JSON or a duplicate key, is an
error (exit 2, naming the file and line), because
miscounting running jobs could overbook a provider; records are checked the same way before they are written.
`log-job start` rejects an id already in the log and `log-job end` a job that already ended. Each record is
written and fsynced as a unit; if that fails (for example `EFBIG` or `ENOSPC`), the log is truncated back to its
previous end and the command exits 2, so a partial line never makes the log unreadable.

The job log and the free-reset inventory are each guarded by an exclusive lock on a sibling `<file>.lock`, held
across every read-check-write, so concurrent `log-job` or `free-resets add|use` calls never lose or corrupt a
record. Both files and their locks are created with mode 0600: the log is append-only, and the inventory is
replaced atomically through a private temporary file. A duplicate key in the inventory's TOML is an error
(exit 2).

## Web dashboard

A local page with five cards: **Now** (every window's usage, reset countdown, credits and each role's current
plan), **Usage history** (every quota on one chart by default, narrowable to one pool, with observed resets, a
projection, a "now" line and the next 7 days' window resets as dashed lines in each series' color; 7D and 5H
toggles show each window kind for every pool, 7D on and 5H off by default, and 5H lines use a lighter shade of
the pool's color), **Free resets**
(the inventory and its add and use forms), **Settings** (the editable overrides and their audit trail) and **Cost
ledger** (per-PR cost, rounds and blockers). The page shows Antigravity (`gemini`) as AGY and its pools as
AGY-Gemini (`Gemini Models`) and AGY-Claude (`Claude and GPT models`); ids, the JSON API, the CLI and stored data
keep the vendor's names. It is plain HTML, CSS and JavaScript with [uPlot](https://github.com/leeoniya/uPlot)
vendored in the package: no CDN, no build step.

### Setup

```sh
quota-router record                 # one reading of every provider into the history database
quota-router web                    # http://127.0.0.1:8787/ (Ctrl-C to stop)
quota-router web --demo             # the same page answered from built-in demo data
quota-router agent install          # macOS: record every 10 minutes and keep `web` running (launchd)
quota-router agent status
quota-router agent uninstall
```

`agent install` writes `~/Library/LaunchAgents/dev.quota-router.record.plist` (runs `record` every 600 seconds) and
`dev.quota-router.web.plist` (keeps `web` running), and loads both with `launchctl bootstrap gui/<uid>`. Both run
the Python that ran `install`, with your `PATH`, `HOME` and `XDG_*` variables, and log to
`$XDG_STATE_HOME/quota-router/logs/`. Re-run `install` after moving the virtual environment or changing the port;
`--no-launchctl` only writes the files.

**Remote access (phone).** Install [Tailscale](https://tailscale.com) on the Mac and the phone, then:

```sh
tailscale serve --bg 8787          # https://<mac>.<tailnet>.ts.net/ -> http://127.0.0.1:8787
```

and add the name the browser will send as `Host` to the config, then restart `web` (`agent install` again):

```toml
[web]
port = 8787
allowed_hosts = ["mac.tail1234.ts.net"]    # exactly as in the URL, without https://
project = "~/repos/my-project/.quota-router.toml"   # optional: show this project's role plans
keep_days = 90                             # history kept by `record` (1 to 36500 days; default 90)
```

If the port is already in use (for example by a running `web` agent), `web` prints one line naming the address
and exits 2.

Never use `tailscale funnel` or another public tunnel: the page has no login of its own.

### History

`quota-router record` runs every sensor once (as `status` does, so the Claude probe follows its usual guards) and
saves each provider's reading to `$XDG_STATE_HOME/quota-router/quota.db` (SQLite in WAL mode, mode 0600). It exits
as `status` does. Concurrent runs are safe: every write is one `BEGIN IMMEDIATE` transaction with a busy timeout,
and first-time setup runs under a file lock. In the same transaction, `record` deletes snapshots recorded more than
`[web] keep_days` (default 90) days earlier, with their readings (see the ledger's `quota_delta` below).

The page reads the **latest recorded** reading (`/api/status`), re-checked against the current time, so a reading
older than `max_age_seconds` shows as `stale`. **Refresh** runs a live collection and records it. The button shows
**Refreshing…** until the page finishes reloading the readings. If another tab is refreshing, the page waits
for that collection to finish. Use `quota-router web --verbose` to log each sensor's duration in milliseconds.

In the history chart a **reset** is a drop in used% together with a later reset time. The **projection** is a
least-squares line fit to readings since the last reset (at least 3 spanning 30 minutes), extended to the
window's reset and clamped to 0-100%: the pace so far, for display only. The fit also drops every reading up to the
last one whose own reset time had passed by the latest reading, and every reading taken before the latest such
reset time, so a reset hidden by a gap in the recordings (no drop seen) is not fitted across. A window missing
from its provider's latest recorded snapshot (for example a Codex five-hour window that is no longer reported, or
any window when the latest report is `unknown` or carries credits only) gets no projection. The planner reads the
history only for the advisory [pace](#pace-advisory), read-only, and applies it only to windows in the live
reading.

If the web server restarts while the dashboard is open, the next attempted change shows a **Reload** banner.
Reload the page to get the new token, then try the action again yourself.

### Overrides

The Settings card writes `overrides.json` beside `config.toml` (by default `~/.config/quota-router/`); `config.toml`
is never rewritten:

```json
{"version": 1, "values": {"providers.codex.allow_credits": true, "providers.claude.stop_at.five_hour": 90}}
```

Editable keys: `claude.probe`, and per provider `allow_credits`, `stop_at.<window>`, `max_concurrent` and, where
`config.toml` sets an `orchestrator_floor`, `orchestrator_floor.reserve`. Setting `providers.claude.stop_at.seven_day`
in `overrides.json` (or from the Settings card) sets a fixed number that replaces a daily schedule; clearing the
override restores the schedule. Each override is checked exactly like
the same value in `config.toml`; an invalid file, an unknown key or a bad value is a configuration error (exit 2)
naming the file and the key. `status` lists the values that are overridden. Every change from the page, every
free-reset change and every ledger change is recorded in the `audit` table. Free-reset changes, from the CLI or the
page, name their target `free_resets/<provider>`.

### Cost ledger

```sh
quota-router ledger add --repo owner/repo --pr 12 --kind review --round 1 --provider claude --model opus \
  --effort high --tokens 182000 --started 2026-12-10T18:00:00Z --ended 2026-12-10T18:40:00Z \
  --verdict request_changes --blockers 2
quota-router ledger list [--repo R] [--pr N] [--json]
quota-router ledger edit ID --note "..." [--clear FIELD]
quota-router ledger rm ID                 # soft delete
quota-router ledger rollup [--repo R] [--json]
```

`--kind` is `code`, `fix`, `review`, `plan`, `data` or `other`. Unless `--usd` is given, `usd_estimate` is
`tokens` times the model's blended API-equivalent price from the config:

```toml
[prices."opus"]
usd_per_mtok = 10.0       # USD per million tokens, input and output blended
estimated = true
source = "how the figure was derived"
```

The ledger also shows each job's `quota_delta`: for each of the provider's windows, its recorded reading nearest
before `started_at` and nearest after `ended_at`, matched on that window's own observation time and compared at
full precision (each within 30 minutes; a window with no reading on one side shows `null` there, and the whole
delta is null when one side has no reading at all). It is computed whenever the entry is shown, from the
snapshots still in the history: it is available while a snapshot holding a reading within 30 minutes before the
start, and one holding a reading within 30 minutes after the end, are both kept. Retention removes snapshots by
when they were recorded (`keep_days`), not by job age, so a delta can disappear once its nearest snapshots age
out, and a stale reading recorded again later can keep one longer. The rollup per PR gives rounds,
jobs, tokens, `coder_usd` (every job that isn't a review), `review_usd`, blockers and `usd_per_blocker`
(`review_usd / blockers`).

### JSON API

All under `/api/`, JSON in and out, errors as `{"error": "..."}` with a 4xx or 5xx status. A mutation refused by
the `X-QR-Token` check returns 403 with an additional `"code": "invalid_page_token"` field.

`POST /api/refresh` returns 429 if a refresh is running. `GET /api/status?after_refresh=1` waits for it to
finish before reading the store. Plain `GET /api/status` reads immediately.

Both responses include each provider's effective `allow_credits` and each window's `stop_at` and
`stop_at_reached`, using the current config and overrides. Scheduled windows also include
`stop_at_schedule` with the schedule label and day. When the day is unknown, `stop_at` is `null` and
`stop_at_reached` is false. Now and History use these status fields independently of the Settings form.

Other endpoints include
`GET /api/history?range=5h|24h|7d|30d`, `GET /api/resets`, `POST /api/free-resets`,
`POST /api/free-resets/use`, `GET|PATCH /api/settings`, `GET /api/audit?limit=`, `GET|POST /api/ledger`,
`GET|PATCH|DELETE /api/ledger/<id>`, `GET /api/ledger/rollup?repo=`. Static files are served from `/` (index.html)
and `/<path>`.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | `status`, `record`: every requested provider is `ok`. `doctor`: every check passed. `advise`: always |
| 1 | `doctor`: at least one check failed |
| 2 | usage or configuration error |
| 3 | `status`, `record`: at least one provider is `stale` or `unknown` (`record` saves it anyway). `plan`: hold |
| 4 | `plan`: wait |
| 5 | `plan`: every candidate vetoed |

`plan` exits 0 when it picks a candidate to run. Errors in the user config, project config, free-reset inventory
or job log are configuration errors (exit 2) with the file name and the problem. Pace never changes an exit
code: a missing or unreadable history is no pace.

## Roadmap

- Use the job log's measured deltas for reporting per role and model (still never for estimates the vendor
  doesn't make).
- A CodexBar adapter as an alternative sensor.
- Pace: "≈ N jobs" from the ledger's median `quota_delta` per provider, model and kind (once there are at least
  5 jobs); a dashboard card for `advise`.

## License

MIT
