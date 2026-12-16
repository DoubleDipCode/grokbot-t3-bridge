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
CODEX_HOOKS="$HOME/.codex/hooks.json"

# Load config and resolve/validate all target paths before creating or modifying anything.
# The optional local config ($DEST/config) is never created or overwritten here.
# shellcheck source=hooks/config-lib.sh
. "$SRC/hooks/config-lib.sh"
grokbot_load_config "$DEST/config"
grokbot_resolve_claude_dirs
grokbot_resolve_antigravity_dirs

grokbot_assert_under_root "$DEST"
grokbot_assert_under_root "$CODEX_HOOKS"
for dir in ${CLAUDE_DIRS[@]+"${CLAUDE_DIRS[@]}"}; do
  grokbot_assert_under_root "$dir/settings.json"
done
for dir in ${ANTIGRAVITY_DIRS[@]+"${ANTIGRAVITY_DIRS[@]}"}; do
  grokbot_assert_under_root "$dir/config/hooks.json"
done

# 1. Copy the scripts.
mkdir -p "$DEST"
chmod 700 "$DEST"
cp "$SRC/hooks/notify.sh" "$SRC/hooks/set-webhook.sh" "$SRC/hooks/config-lib.sh" "$SRC/hooks/registry-lib.sh" "$SRC/hooks/openbot-sign.py" "$DEST/"
cp "$SRC/hooks/atoll-lib.sh" "$SRC/hooks/set-atoll-key.sh" "$SRC/hooks/atoll-shadow-compare.sh" "$DEST/"
chmod 700 "$DEST/atoll-lib.sh" "$DEST/set-atoll-key.sh" "$DEST/atoll-shadow-compare.sh"
chmod 700 "$DEST/notify.sh" "$DEST/set-webhook.sh" "$DEST/config-lib.sh" "$DEST/registry-lib.sh" "$DEST/openbot-sign.py"
echo "Installed scripts to $DEST"

backup() {
  [ -f "$1" ] && cp -p "$1" "$1.bak-grokbot-$STAMP" && echo "  Backed up $1 to $1.bak-grokbot-$STAMP"
  return 0
}

# add_hook <file> <event> <entry-json>
# Appends {"hooks":[entry]} to .hooks.<event> unless a hook for that event already runs
# grokbot-hooks/notify.sh. Repairs stale bridge commands in place and drops stale duplicates
# when a valid handler already exists. Merges into the existing JSON: every other key is kept as is.
# Nothing from the file is printed, since Claude settings can hold secrets.
add_hook() {
  local file="$1" event="$2" entry="$3" tmp counts valid_count stale_count bridge_re
  bridge_re='^\s*(?:"[^"]*grokbot-hooks/notify\.sh"|'\''[^'\'']*grokbot-hooks/notify\.sh'\''|\S*grokbot-hooks/notify\.sh)(?:\s|$)'
  if ! jq -e . "$file" >/dev/null 2>&1; then
    echo "  warning: $file is not valid JSON, skipping it (fix it and run install.sh again)" >&2
    return
  fi
  counts="$(jq -r --arg ev "$event" --arg re "$bridge_re" --argjson entry "$entry" '
    def is_cmd_str: type == "object" and ((.command? | type) == "string");
    def is_bridge: is_cmd_str and (.command == $entry.command or (.command | test($re)));
    [ .hooks[$ev][]?.hooks[]? | select(is_bridge) | .command ] as $cmds
    | [ ($cmds | map(select(. == $entry.command)) | length),
        ($cmds | map(select(. != $entry.command)) | length) ]
    | "\(.[0]) \(.[1])"
  ' "$file")"
  read -r valid_count stale_count <<< "$counts"
  if [ "$valid_count" -gt 0 ] && [ "$stale_count" -eq 0 ] && [ -x "$NOTIFY" ]; then
    echo "  $event hook already present in $file, leaving it alone"
    return
  fi
  backup "$file"
  tmp="$(mktemp)"
  if [ "$valid_count" -eq 0 ] && [ "$stale_count" -eq 0 ]; then
    jq --arg ev "$event" --argjson entry "$entry" \
      '.hooks = (.hooks // {}) | .hooks[$ev] = ((.hooks[$ev] // []) + [{hooks: [$entry]}])' "$file" > "$tmp"
    cat "$tmp" > "$file"   # keep the original file's permissions
    rm -f "$tmp"
    echo "  Added $event hook to $file"
  elif [ "$valid_count" -eq 0 ]; then
    jq --arg ev "$event" --arg re "$bridge_re" --argjson entry "$entry" '
      def is_cmd_str: type == "object" and ((.command? | type) == "string");
      def is_bridge: is_cmd_str and (.command == $entry.command or (.command | test($re)));
      .hooks[$ev] |= map(
        if type == "object" and (.hooks | type) == "array" then
          .hooks |= map(
            if is_bridge then
              .command = $entry.command
            else
              .
            end
          )
        else
          .
        end
      )' "$file" > "$tmp"
    cat "$tmp" > "$file"
    rm -f "$tmp"
    echo "  Updated $event hook in $file"
  else
    jq --arg ev "$event" --arg re "$bridge_re" --argjson entry "$entry" '
      def is_cmd_str: type == "object" and ((.command? | type) == "string");
      def is_stale_bridge:
        is_cmd_str and (.command != $entry.command) and (.command | test($re));
      .hooks[$ev] |= map(
        if type == "object" and (.hooks | type) == "array" then
          .hooks as $orig
          | ($orig | map(select(is_stale_bridge | not))) as $kept
          | if ($kept | length) == 0 and ($orig | length) > 0 then
              empty
            else
              .hooks = $kept
            end
        else
          .
        end
      )' "$file" > "$tmp"
    cat "$tmp" > "$file"
    rm -f "$tmp"
    echo "  Updated $event hook in $file"
  fi
}

# 2. Codex: ~/.codex/hooks.json (created if missing).
#    Stop pings at turn end; PermissionRequest writes a local log line only (no ping) when Codex is about to ask for approval;
#    UserPromptSubmit records the turn start (sends nothing) so a turn that dies before Stop is noticed.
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
  local file="$1" tmp created= counts valid_start stale_start valid_stop stale_stop
  local mode_start mode_stop msg
  local re_start='^\s*(?:"[^"]*grokbot-hooks/notify\.sh"|'\''[^'\'']*grokbot-hooks/notify\.sh'\''|\S*grokbot-hooks/notify\.sh)\s+antigravity-start\s*$'
  local re_stop='^\s*(?:"[^"]*grokbot-hooks/notify\.sh"|'\''[^'\'']*grokbot-hooks/notify\.sh'\''|\S*grokbot-hooks/notify\.sh)\s+antigravity\s*$'
  local cmd_start="$NOTIFY antigravity-start"
  local cmd_stop="$NOTIFY antigravity"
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
  # (an older install, or one added by hand) gets the missing one, and stale paths are repaired in place
  # (or pruned when a valid handler already exists). The command must end with the mode so
  # antigravity-start does not count as antigravity.
  counts="$(jq -r --arg re_start "$re_start" --arg re_stop "$re_stop" --arg cmd_start "$cmd_start" --arg cmd_stop "$cmd_stop" '
    def is_cmd_str: type == "object" and ((.command? | type) == "string");
    def count_ev($ev; $re; $cmd):
      [.[]? | objects | .[$ev]? | arrays | .[] | select(is_cmd_str) | .command | select(. == $cmd or test($re))] as $cmds
      | [ (if ($cmds | any(. == $cmd)) then 1 else 0 end),
          (if ($cmds | any(. != $cmd)) then 1 else 0 end) ];
    (count_ev("PreInvocation"; $re_start; $cmd_start) + count_ev("Stop"; $re_stop; $cmd_stop))
    | "\(.[0]) \(.[1]) \(.[2]) \(.[3])"
  ' "$file")"
  read -r valid_start stale_start valid_stop stale_stop <<< "$counts"
  if [ "$valid_start" = 1 ] && [ "$stale_start" = 0 ] && [ "$valid_stop" = 1 ] && [ "$stale_stop" = 0 ] && [ -x "$NOTIFY" ]; then
    echo "  Antigravity hooks already present in $file, leaving them alone"
    return
  fi
  if [ "$valid_start" = 1 ] && [ "$stale_start" = 0 ] && [ -x "$NOTIFY" ]; then
    mode_start=ok
  elif [ "$valid_start" = 0 ] && [ "$stale_start" = 0 ]; then
    mode_start=add
  elif [ "$valid_start" = 0 ]; then
    mode_start=replace
  else
    mode_start=remove
  fi
  if [ "$valid_stop" = 1 ] && [ "$stale_stop" = 0 ] && [ -x "$NOTIFY" ]; then
    mode_stop=ok
  elif [ "$valid_stop" = 0 ] && [ "$stale_stop" = 0 ]; then
    mode_stop=add
  elif [ "$valid_stop" = 0 ]; then
    mode_stop=replace
  else
    mode_stop=remove
  fi
  if [ "$mode_start" = replace ] || [ "$mode_start" = remove ] || [ "$mode_stop" = replace ] || [ "$mode_stop" = remove ]; then
    msg="Updated Antigravity hooks in $file"
  else
    msg="Added Antigravity hooks to $file"
  fi
  [ -n "$created" ] || backup "$file"
  tmp="$(mktemp)"
  jq --arg re_start "$re_start" --arg re_stop "$re_stop" \
     --arg cmd_start "$cmd_start" --arg cmd_stop "$cmd_stop" \
     --arg mode_start "$mode_start" --arg mode_stop "$mode_stop" '
    def is_cmd_str: type == "object" and ((.command? | type) == "string");
    def is_stale_bridge($re; $cmd):
      is_cmd_str and (.command | (test($re) and . != $cmd));
    def fix_event($ev; $re; $cmd; $to; $mode):
      if $mode == "ok" then .
      elif $mode == "add" then
        .["grokbot-t3-bridge"][$ev] = ((.["grokbot-t3-bridge"][$ev] // []) + [{type:"command",command:$cmd,timeout:$to}])
      elif $mode == "replace" then
        with_entries(
          if (.value | type) == "object" and (.value[$ev] | type) == "array" then
            .value[$ev] |= map(
              if is_stale_bridge($re; $cmd) then
                .command = $cmd
              else
                .
              end
            )
          else
            .
          end
        )
      else
        with_entries(
          .value as $old
          | if ($old | type) == "object" and ($old[$ev] | type) == "array" then
              ($old[$ev]) as $orig
              | ($orig | map(select(is_stale_bridge($re; $cmd) | not))) as $kept
              | (if ($kept | length) == 0 and ($orig | length) > 0 then
                   ($old | del(.[$ev]))
                 else
                   ($old | .[$ev] = $kept)
                 end) as $new
              | if ($new | length) == 0 and ($old | length) > 0 then
                  empty
                else
                  .value = $new
                end
            else
              .
            end
        )
      end;
    fix_event("PreInvocation"; $re_start; $cmd_start; 10; $mode_start)
    | fix_event("Stop"; $re_stop; $cmd_stop; 15; $mode_stop)
  ' "$file" > "$tmp"
  cat "$tmp" > "$file"   # keep the original file's permissions
  rm -f "$tmp"
  echo "  $msg"
}
echo "Antigravity:"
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
