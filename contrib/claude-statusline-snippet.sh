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
# What it writes: each window from `rate_limits` with its own `source_at` (the time of this session's last API
# reply, read from its transcript), merged with the windows already in the file. Some refreshes carry only one
# window; a retained window keeps its own older `source_at`, so quota-router can tell it is old. Windows whose
# reset has passed are dropped. Every open session runs the status line, and an idle one keeps repeating the
# limits from its last reply, so a window is only replaced by one with an equal or newer `source_at`. A window
# that is present but malformed removes the stored copy instead of leaving the old one. When the
# transcript time can't be read, nothing is written (an unverified time would make old numbers look fresh).
# `updated` records the last write and is informational only. Set QUOTA_ROUTER_CLAUDE_FILE to write elsewhere.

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
  def valid: type == "object"
    and (.used_percentage | type) == "number" and .used_percentage >= 0 and .used_percentage <= 100
    and (.resets_at | type) == "number";
  select(.rate_limits and $src > 0) | (now | floor) as $now
  | (($old[0] // {}) | if type == "object" then . else {} end
     | with_entries(select((.value | type) == "object" and ((.value.resets_at // 0) > $now)))) as $kept
  | reduce (.rate_limits | to_entries[] | select(.value != null)) as $w ($kept;
      if ($w.value | valid | not) then del(.[$w.key])
      elif (.[$w.key].source_at // 0) <= $src then .[$w.key] = ($w.value + {source_at: $src})
      else . end)
  | . + {updated: $now}' 2>/dev/null)

if [ -n "$merged" ]; then
  dir=$(dirname "$file")
  mkdir -p "$dir"
  tmp=$(mktemp "$file.XXXXXX") && printf '%s\n' "$merged" > "$tmp" && mv "$tmp" "$file"
fi

# When used as the whole status line, print something short.
printf '%s' "$input" | jq -r '
  [(.rate_limits.five_hour.used_percentage | select(. != null) | "5h:\(.)%"),
   (.rate_limits.seven_day.used_percentage | select(. != null) | "7d:\(.)%")] | join(" ")' 2>/dev/null
