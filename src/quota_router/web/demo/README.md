# Demo fixtures

`quota-router web --demo` answers each GET endpoint from one file here. Query strings other than `range` are
ignored in demo mode (the page filters ledger entries itself). Mutations return 200 with the echoed body and change
nothing.

| File | Answers |
| --- | --- |
| `status.json` | `GET /api/status` |
| `history-5h.json` | `GET /api/history?range=5h` |
| `history-24h.json` | `GET /api/history?range=24h` |
| `history-7d.json` | `GET /api/history?range=7d` |
| `history-30d.json` | `GET /api/history?range=30d` |
| `resets.json` | `GET /api/resets` |
| `settings.json` | `GET /api/settings` |
| `audit.json` | `GET /api/audit` |
| `ledger.json` | `GET /api/ledger` |
| `ledger-rollup.json` | `GET /api/ledger/rollup` |

The data is invented but shaped like real readings, all as of `2026-12-10T20:00:00Z` (the page counts down from each
response's `now`, so the demo always looks current):

- Claude `five_hour` and `seven_day` (status `ok`), with the one projection, on `seven_day`.
- Codex `weekly` at 100% since 2026-12-09, credits balance falling to 1336.51, `ordinary_usage_allowed = false`.
- Gemini's two pools (`Gemini Models`, `Claude and GPT models`), each `weekly` and `five_hour`, status `stale`.
- History every 10 minutes for 5h, 24h and 7d, and hourly for 30d, with observed resets.
- Two free resets, settings from every source (default, config, override), audit entries, and 20 ledger entries
  over 7 PRs plus one plan job, including paired reviews with blockers and a running job.
- Prices behind `usd_estimate` are illustrative (opus 15, haiku 1.6, gpt-6.2-sol 3.5, gpt-6.2-astra 8,
  gemini-4-neon 2.5 USD per million tokens). `usd_per_blocker` is `review_usd / blockers`.
