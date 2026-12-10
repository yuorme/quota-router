#!/usr/bin/env bash
# Save Claude Code's rate limits for quota-router.
#
# Claude Code pipes a JSON object to your status line command on every refresh. For Claude.ai subscription
# logins it includes `rate_limits` (five_hour / seven_day: used_percentage, resets_at in Unix seconds). This is
# the only place those vendor numbers appear, so this snippet copies them to ~/.claude/rate-limits.json, which
# the quota-router Claude sensor reads. It sends nothing anywhere and never reads credentials.
#
# Use it one of two ways (needs jq):
#   1. As the whole status line, in ~/.claude/settings.json:
#        "statusLine": {"type": "command", "command": "bash /path/to/claude-statusline-snippet.sh"}
#   2. Inside your own status line script, right after you read stdin into $input:
#        printf '%s' "$input" | bash /path/to/claude-statusline-snippet.sh >/dev/null
#
# What it writes: each window from `rate_limits`, merged with the windows already in the file (some refreshes
# carry only one window), minus windows whose reset time has passed; plus `updated` (now) and `source_at` (the
# time of this session's last API reply, read from its transcript; 0 if unknown). Every open session runs the
# status line, and an idle one keeps repeating the limits from its last reply, so a write whose `source_at` is
# older than the file's is skipped (so is one with an unknown `source_at`, once the file has a known one).
# Set QUOTA_ROUTER_CLAUDE_FILE to write somewhere else.

input=$(cat)
file="${QUOTA_ROUTER_CLAUDE_FILE:-$HOME/.claude/rate-limits.json}"

src=0
transcript=$(printf '%s' "$input" | jq -r '.transcript_path // empty' 2>/dev/null)
if [ -n "$transcript" ] && [ -f "$transcript" ]; then
  src=$(tail -n 400 "$transcript" | jq -rs '
    [.[] | select(.type == "assistant" and .message.usage != null) | .timestamp] | last // empty
    | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601' 2>/dev/null)
  [ -z "$src" ] && src=0
fi

merged=$(printf '%s' "$input" | jq -c --argjson src "$src" \
  --slurpfile old <(cat "$file" 2>/dev/null || echo '{}') '
  select(.rate_limits) | (now | floor) as $now | ($old[0] // {}) as $o
  | select($src >= ($o.source_at // 0))
  | ($o | with_entries(select((.value | type) == "object" and ((.value.resets_at // 0) > $now))))
    + (.rate_limits | with_entries(select(.value != null)))
    + {updated: $now, source_at: $src}' 2>/dev/null)

if [ -n "$merged" ]; then
  mkdir -p "$(dirname "$file")"
  printf '%s\n' "$merged" > "$file.tmp.$$" && mv "$file.tmp.$$" "$file"
fi

# When used as the whole status line, print something short.
printf '%s' "$input" | jq -r '
  [(.rate_limits.five_hour.used_percentage | select(. != null) | "5h:\(.)%"),
   (.rate_limits.seven_day.used_percentage | select(. != null) | "7d:\(.)%")] | join(" ")' 2>/dev/null
