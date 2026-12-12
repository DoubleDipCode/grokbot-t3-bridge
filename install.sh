#!/bin/bash
# Install the Grok Bot turn-start, turn-end and approval-prompt hooks for Codex, Claude Code and Antigravity.
# Safe to run more than once: it only adds an entry if the event does not already run notify.sh,
# and backs up a config file (<file>.bak-grokbot-<timestamp>) only when it is about to change it.
set -euo pipefail

for bin in jq git curl; do
  command -v "$bin" >/dev/null 2>&1 || { echo "error: $bin is required but not on PATH" >&2; exit 1; }
done

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/.grokbot-hooks"
NOTIFY="$DEST/notify.sh"
STAMP="$(date +%Y%m%d-%H%M%S)"

# 1. Copy the scripts.
mkdir -p "$DEST"
chmod 700 "$DEST"
cp "$SRC/hooks/notify.sh" "$SRC/hooks/set-webhook.sh" "$SRC/hooks/config-lib.sh" "$SRC/hooks/registry-lib.sh" "$SRC/hooks/openbot-sign.py" "$DEST/"
cp "$SRC/hooks/atoll-lib.sh" "$SRC/hooks/set-atoll-key.sh" "$SRC/hooks/atoll-shadow-compare.sh" "$DEST/"
chmod 700 "$DEST/atoll-lib.sh" "$DEST/set-atoll-key.sh" "$DEST/atoll-shadow-compare.sh"
chmod 700 "$DEST/notify.sh" "$DEST/set-webhook.sh" "$DEST/config-lib.sh" "$DEST/registry-lib.sh" "$DEST/openbot-sign.py"
echo "Installed scripts to $DEST"
# The optional local config ($DEST/config) is never created or overwritten here.
# shellcheck source=hooks/config-lib.sh
. "$SRC/hooks/config-lib.sh"
grokbot_load_config "$DEST/config"

backup() {
  [ -f "$1" ] && cp -p "$1" "$1.bak-grokbot-$STAMP" && echo "  Backed up $1 to $1.bak-grokbot-$STAMP"
  return 0
}

# add_hook <file> <event> <entry-json>
# Appends {"hooks":[entry]} to .hooks.<event> unless a hook for that event already runs
# grokbot-hooks/notify.sh. Merges into the existing JSON: every other key is kept as is.
# Nothing from the file is printed, since Claude settings can hold secrets.
add_hook() {
  local file="$1" event="$2" entry="$3" tmp
  if ! jq -e . "$file" >/dev/null 2>&1; then
    echo "  warning: $file is not valid JSON, skipping it (fix it and run install.sh again)" >&2
    return
  fi
  if jq -e --arg ev "$event" '[.hooks[$ev][]?.hooks[]?.command // empty | select(contains("grokbot-hooks/notify.sh"))] | length > 0' "$file" >/dev/null; then
    echo "  $event hook already present in $file, leaving it alone"
    return
  fi
  backup "$file"
  tmp="$(mktemp)"
  jq --arg ev "$event" --argjson entry "$entry" \
    '.hooks = (.hooks // {}) | .hooks[$ev] = ((.hooks[$ev] // []) + [{hooks: [$entry]}])' "$file" > "$tmp"
  cat "$tmp" > "$file"   # keep the original file's permissions
  rm -f "$tmp"
  echo "  Added $event hook to $file"
}

# 2. Codex: ~/.codex/hooks.json (created if missing).
#    Stop pings at turn end; PermissionRequest writes a local log line only (no ping) when Codex is about to ask for approval;
#    UserPromptSubmit records the turn start (sends nothing) so a turn that dies before Stop is noticed.
CODEX_HOOKS="$HOME/.codex/hooks.json"
echo "Codex:"
mkdir -p "$HOME/.codex"
if [ ! -f "$CODEX_HOOKS" ]; then
  echo '{"hooks":{}}' > "$CODEX_HOOKS"
  echo "  Created $CODEX_HOOKS"
fi
add_hook "$CODEX_HOOKS" Stop "$(jq -n --arg cmd "$NOTIFY codex" \
  '{type:"command",command:$cmd,timeout:15,statusMessage:"Notifying Grok Bot"}')"
add_hook "$CODEX_HOOKS" PermissionRequest "$(jq -n --arg cmd "$NOTIFY codex-permission" \
  '{type:"command",command:$cmd,timeout:15,statusMessage:"Notifying Grok Bot"}')"
add_hook "$CODEX_HOOKS" UserPromptSubmit "$(jq -n --arg cmd "$NOTIFY codex-start" \
  '{type:"command",command:$cmd,timeout:5,statusMessage:"Recording turn start"}')"

# 3. Claude Code: every config dir that exists. Tools that run Claude Code with several accounts or
#    providers set CLAUDE_CONFIG_DIR to a different directory each, so ~/.claude alone is not enough.
#    Dirs used: ~/.claude, $CLAUDE_CONFIG_DIR and every ~/.claude-* directory that has a settings.json.
#    GROKBOT_CLAUDE_DIRS (colon separated, like PATH) replaces that list; GROKBOT_EXTRA_CLAUDE_DIRS adds
#    to it. Both can also be set in $DEST/config (see examples/config.example).
echo "Claude Code:"
grokbot_resolve_claude_dirs
for dir in ${CLAUDE_DIRS_MISSING[@]+"${CLAUDE_DIRS_MISSING[@]}"}; do
  echo "  $dir not found, skipping"
done
for dir in ${CLAUDE_DIRS[@]+"${CLAUDE_DIRS[@]}"}; do
  settings="$dir/settings.json"
  if [ ! -f "$settings" ]; then
    echo '{}' > "$settings"
    echo "  Created $settings"
  fi
  add_hook "$settings" Stop "$(jq -n --arg cmd "$NOTIFY claude" \
    '{type:"command",command:$cmd,timeout:15}')"
  add_hook "$settings" Notification "$(jq -n --arg cmd "$NOTIFY claude-notify" \
    '{type:"command",command:$cmd,timeout:15}')"
  add_hook "$settings" UserPromptSubmit "$(jq -n --arg cmd "$NOTIFY claude-start" \
    '{type:"command",command:$cmd,timeout:5}')"
done
[ "${#CLAUDE_DIRS[@]}" -gt 0 ] || echo "  no Claude config dir found (run install.sh again after installing Claude Code)"

# 4. Antigravity (agy): <gemini dir>/config/hooks.json, a JSON object keyed by hook name. One entry,
#    grokbot-t3-bridge, with PreInvocation (turn start; notify.sh ignores all but the first model call of a
#    turn) and Stop (turn end). Never PreToolUse: a PreToolUse hook that prints {} denies the tool call.
#    Gemini dirs: ~/.gemini if it exists, and every T3 Code Antigravity profile dir
#    (${T3CODE_HOME:-~/.t3}/userdata/providers/antigravity/*/). T3 gives each profile its own hooks.json
#    and never links ~/.gemini's into it, so a profile created later needs install.sh again.
#    GROKBOT_ANTIGRAVITY_DIRS (colon separated) replaces that list; GROKBOT_EXTRA_ANTIGRAVITY_DIRS adds to it.
#    Both can also be set in $DEST/config.
add_agy_hook() {
  local file="$1" tmp created= need_start need_stop
  if [ ! -f "$file" ]; then
    mkdir -p "$(dirname "$file")" && echo '{}' > "$file" || { echo "  warning: cannot create $file, skipping it" >&2; return; }
    created=1
    echo "  Created $file"
  fi
  if ! jq -e 'type == "object"' "$file" >/dev/null 2>&1; then
    echo "  warning: $file is not a JSON object, skipping it (fix it and run install.sh again)" >&2
    return
  fi
  if ! jq -e '(.["grokbot-t3-bridge"] // {}) | type == "object" and all(.[]; type == "array")' "$file" >/dev/null 2>&1; then
    echo "  warning: grokbot-t3-bridge in $file is not an object of handler lists, skipping it" >&2
    return
  fi
  # Each event is checked on its own, under every hook name: a file with only one of the two handlers
  # (an older install, or one added by hand) gets the missing one. The command must end exactly with the
  # mode, so antigravity-start does not count as antigravity.
  has_handler() {
    jq -e --arg ev "$2" --arg re "$3" \
      '[.[]? | objects | .[$ev]? | arrays | .[] | objects | .command? | strings | select(test($re))] | length > 0' "$1" >/dev/null
  }
  has_handler "$file" PreInvocation 'grokbot-hooks/notify\.sh antigravity-start\s*$' && need_start=0 || need_start=1
  has_handler "$file" Stop 'grokbot-hooks/notify\.sh antigravity\s*$' && need_stop=0 || need_stop=1
  unset -f has_handler
  if [ "$need_start$need_stop" = 00 ]; then
    echo "  Antigravity hooks already present in $file, leaving them alone"
    return
  fi
  [ -n "$created" ] || backup "$file"
  tmp="$(mktemp)"
  # Append to the lists under grokbot-t3-bridge: other handlers and events there, and other keys, stay.
  jq --arg start "$NOTIFY antigravity-start" --arg stop "$NOTIFY antigravity" \
     --argjson need_start "$need_start" --argjson need_stop "$need_stop" '
    def add_handler($ev; $h): .["grokbot-t3-bridge"][$ev] = ((.["grokbot-t3-bridge"][$ev] // []) + [$h]);
    (if $need_start == 1 then add_handler("PreInvocation"; {type:"command",command:$start,timeout:10}) else . end)
    | (if $need_stop == 1 then add_handler("Stop"; {type:"command",command:$stop,timeout:15}) else . end)' "$file" > "$tmp"
  cat "$tmp" > "$file"   # keep the original file's permissions
  rm -f "$tmp"
  echo "  Added Antigravity hooks to $file"
}
echo "Antigravity:"
grokbot_resolve_antigravity_dirs
for dir in ${ANTIGRAVITY_DIRS_MISSING[@]+"${ANTIGRAVITY_DIRS_MISSING[@]}"}; do
  echo "  $dir not found, skipping"
done
for dir in ${ANTIGRAVITY_DIRS[@]+"${ANTIGRAVITY_DIRS[@]}"}; do
  add_agy_hook "$dir/config/hooks.json"
done
[ "${#ANTIGRAVITY_DIRS[@]}" -gt 0 ] || echo "  no Antigravity dir found (run install.sh again after installing Antigravity or creating a T3 Antigravity provider)"

cat <<NEXT

Next steps:
  1. Codex only runs hooks you have trusted. Run: codex
     then type /hooks and trust the "Notifying Grok Bot" Stop and PermissionRequest hooks and the
     "Recording turn start" UserPromptSubmit hook. Do this for every Codex home you use, for example
     plain codex and CODEX_HOME=~/.codex-t3/proxy codex.
     Sessions that were already running keep their old hooks, so test in a new thread.
  2. For each bot, create a "T3 callback" webhook routine (Grok Bot, or an OpenBot webhook routine), then run:
       $DEST/set-webhook.sh <bot-name>
     Choose grokbot and paste the URL and the Authorization header value, or choose openbot and
     paste the URL and the signing secret. OpenBot mode needs python3.
  3. Antigravity: a session reads hooks.json when it starts, so test in a new session or thread. T3 gives
     every Antigravity provider profile its own hooks.json: after you add a new Antigravity provider in T3,
     run ./install.sh again (the log shows antigravity-hooks-missing <dir> until you do).
  4. While testing: tail -f $DEST/notify.log  (turns without a marker show up as no-marker)
  5. Optional: tune thresholds or name extra Claude or Antigravity config dirs in $DEST/config
     (copy examples/config.example; install.sh never overwrites it).
NEXT
