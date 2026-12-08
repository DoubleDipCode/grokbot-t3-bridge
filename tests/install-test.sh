#!/bin/bash
# shellcheck disable=SC2015,SC2016 # the A && B || fail lines are checks, not if/else; single quotes keep $HOME literal
# Installer/uninstaller against a temporary HOME. Touches nothing outside it.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
export HOME="$TMP/home"
unset CLAUDE_CONFIG_DIR GROKBOT_CLAUDE_DIRS
mkdir -p "$HOME/.claude" "$HOME/.claude-work" "$HOME/.claude-extra" "$HOME/.codex"
# Existing keys (including a fake secret) and an unrelated hook must survive.
echo '{"env":{"TOKEN":"sekret-value"},"hooks":{"Notification":[{"hooks":[{"type":"command","command":"echo other"}]}]},"model":"x"}' > "$HOME/.claude/settings.json"
echo '{"env":{"TOKEN":"sekret-two"},"hooks":{"Stop":[{"hooks":[{"type":"command","command":"/h/.grokbot-hooks/notify.sh claude"}]}]}}' > "$HOME/.claude-work/settings.json"
# ~/.claude-extra has no settings.json: not auto-detected, so the installer must leave it alone.
cmds() { jq -r --arg ev "$2" '.hooks[$ev][]?.hooks[]?.command' "$1"; }

OUT="$(bash "$REPO/install.sh" 2>&1)"
case "$OUT" in *sekret*) echo 'FAIL: installer printed a secret'; exit 1 ;; esac
for d in .claude .claude-work; do
  f="$HOME/$d/settings.json"
  [ "$(cmds "$f" Notification | grep -c 'grokbot-hooks/notify.sh claude-notify')" = 1 ] || { echo "FAIL: Notification missing in $d"; exit 1; }
  [ "$(cmds "$f" Stop | grep -c 'grokbot-hooks/notify.sh claude$')" = 1 ] || { echo "FAIL: Stop count in $d"; exit 1; }
done
[ ! -e "$HOME/.claude-extra/settings.json" ] || { echo 'FAIL: dir without settings.json picked up'; exit 1; }
[ "$(jq -r '.env.TOKEN' "$HOME/.claude/settings.json")" = sekret-value ] || { echo 'FAIL: env dropped'; exit 1; }
[ "$(jq -r '.model' "$HOME/.claude/settings.json")" = x ] || { echo 'FAIL: key dropped'; exit 1; }
[ "$(cmds "$HOME/.claude/settings.json" Notification | grep -c 'echo other')" = 1 ] || { echo 'FAIL: other hook dropped'; exit 1; }
[ "$(cmds "$HOME/.codex/hooks.json" PermissionRequest | grep -c 'notify.sh codex-permission')" = 1 ] || { echo 'FAIL: codex PermissionRequest'; exit 1; }
[ "$(cmds "$HOME/.codex/hooks.json" Stop | grep -c 'notify.sh codex$')" = 1 ] || { echo 'FAIL: codex Stop'; exit 1; }
for d in .claude .claude-work; do
  [ "$(cmds "$HOME/$d/settings.json" UserPromptSubmit | grep -c 'grokbot-hooks/notify.sh claude-start$')" = 1 ] || { echo "FAIL: UserPromptSubmit in $d"; exit 1; }
done
[ "$(cmds "$HOME/.codex/hooks.json" UserPromptSubmit | grep -c 'notify.sh codex-start$')" = 1 ] || { echo 'FAIL: codex UserPromptSubmit'; exit 1; }
[ -x "$HOME/.grokbot-hooks/registry-lib.sh" ] || { echo 'FAIL: registry-lib.sh not installed'; exit 1; }
[ -x "$HOME/.grokbot-hooks/openbot-sign.py" ] || { echo 'FAIL: openbot-sign.py not installed'; exit 1; }
# Idempotent: a second run changes nothing and makes no new backup.
before="$(find "$HOME" -name '*.bak-grokbot-*' | wc -l | tr -d ' ')"
sum1="$(cat "$HOME"/.claude*/settings.json "$HOME/.codex/hooks.json" | shasum)"
bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(cat "$HOME"/.claude*/settings.json "$HOME/.codex/hooks.json" | shasum)" = "$sum1" ] || { echo 'FAIL: second run changed files'; exit 1; }
[ "$(find "$HOME" -name '*.bak-grokbot-*' | wc -l | tr -d ' ')" = "$before" ] || { echo 'FAIL: second run made backups'; exit 1; }
# Invalid JSON is skipped, not clobbered.
printf '{ broken' > "$HOME/.claude-work/settings.json"
bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(cat "$HOME/.claude-work/settings.json")" = '{ broken' ] || { echo 'FAIL: invalid JSON modified'; exit 1; }
echo '{}' > "$HOME/.claude-work/settings.json"; bash "$REPO/install.sh" >/dev/null 2>&1
# A custom list is honoured and a missing dir is skipped.
mkdir "$HOME/custom dir"
GROKBOT_CLAUDE_DIRS="$HOME/custom dir:$HOME/nope" bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(cmds "$HOME/custom dir/settings.json" Notification | grep -c claude-notify)" = 1 ] || { echo 'FAIL: custom dir'; exit 1; }
[ ! -e "$HOME/nope" ] || { echo 'FAIL: created missing dir'; exit 1; }
# Uninstall removes ours everywhere and keeps the rest.
bash "$REPO/uninstall.sh" >/dev/null 2>&1
GROKBOT_CLAUDE_DIRS="$HOME/custom dir" bash "$REPO/uninstall.sh" >/dev/null 2>&1
grep -rl 'grokbot-hooks/notify.sh' "$HOME"/.claude*/settings.json "$HOME/custom dir/settings.json" "$HOME/.codex/hooks.json" 2>/dev/null | grep -v bak && { echo 'FAIL: hook left behind'; exit 1; }
[ "$(jq -r '.env.TOKEN' "$HOME/.claude/settings.json")" = sekret-value ] || { echo 'FAIL: uninstall dropped env'; exit 1; }
[ "$(cmds "$HOME/.claude/settings.json" Notification)" = 'echo other' ] || { echo 'FAIL: uninstall dropped other hook'; exit 1; }

# --- Auto-detect, override and config file, in a fresh HOME. ---
export HOME="$TMP/home2"
mkdir -p "$HOME/.codex" "$HOME/.claude-a b" "$HOME/.claude-nosettings" "$HOME/.claude-old.bak" \
  "$HOME/.claude-real" "$TMP/ext dir" "$TMP/override" "$TMP/envdir" "$TMP/cce"
echo '{}' > "$HOME/.claude-a b/settings.json"        # picked up, name has a space
echo '{}' > "$HOME/.claude-old.bak/settings.json"    # backup-looking name: skipped
echo '{}' > "$HOME/.claude-real/settings.json"
ln -s "$HOME/.claude-real" "$HOME/.claude-link"      # symlinked dir: skipped (it would repeat .claude-real)
echo '{}' > "$HOME/.claude-file"                      # a file, not a dir: skipped
has() { [ "$(cmds "$1/settings.json" Stop 2>/dev/null | grep -c 'grokbot-hooks/notify.sh claude$')" = 1 ]; }
hasnt() { [ ! -f "$1/settings.json" ] || ! grep -q 'grokbot-hooks/notify.sh' "$1/settings.json"; }
# No ~/.claude at all, CLAUDE_CONFIG_DIR is added.
CLAUDE_CONFIG_DIR="$TMP/cce" bash "$REPO/install.sh" >/dev/null 2>&1
has "$HOME/.claude-a b" || { echo 'FAIL: auto-detect missed dir with settings.json and a space'; exit 1; }
has "$HOME/.claude-real" || { echo 'FAIL: auto-detect missed real dir'; exit 1; }
has "$TMP/cce" || { echo 'FAIL: CLAUDE_CONFIG_DIR not used'; exit 1; }
hasnt "$HOME/.claude-nosettings" || { echo 'FAIL: dir without settings.json touched'; exit 1; }
hasnt "$HOME/.claude-old.bak" || { echo 'FAIL: backup dir touched'; exit 1; }
[ ! -e "$HOME/.claude" ] || { echo 'FAIL: created ~/.claude'; exit 1; }
[ "$(cmds "$HOME/.claude-real/settings.json" Stop | grep -c notify.sh)" = 1 ] || { echo 'FAIL: symlink dir double-installed'; exit 1; }
[ "$(cat "$HOME/.claude-file")" = '{}' ] || { echo 'FAIL: file touched'; exit 1; }
CLAUDE_CONFIG_DIR="$TMP/cce" bash "$REPO/uninstall.sh" >/dev/null 2>&1
hasnt "$HOME/.claude-a b" && hasnt "$HOME/.claude-real" && hasnt "$TMP/cce" || { echo 'FAIL: uninstall missed auto-detected dirs'; exit 1; }

# Config file: parsed, never run; extra dirs, override, precedence, never overwritten by install.sh.
CFG="$HOME/.grokbot-hooks/config"
cat > "$CFG" <<CONFIG
# comment
GROKBOT_STALL_MINUTES=7
BOGUS_KEY=ignored
touch "$TMP/ran-as-code"
GROKBOT_STATE_DIR=\$(touch "$TMP/ran-as-substitution")
export GROKBOT_EXTRA_CLAUDE_DIRS = "$TMP/ext dir:\$HOME/missing-extra"
CONFIG
printf '# my note\n' >> "$CFG"
sum_cfg="$(shasum < "$CFG")"
bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(shasum < "$CFG")" = "$sum_cfg" ] || { echo 'FAIL: install.sh changed the config file'; exit 1; }
[ ! -e "$TMP/ran-as-code" ] && [ ! -e "$TMP/ran-as-substitution" ] || { echo 'FAIL: config file ran code'; exit 1; }
has "$TMP/ext dir" || { echo 'FAIL: GROKBOT_EXTRA_CLAUDE_DIRS from config not used'; exit 1; }
has "$HOME/.claude-a b" || { echo 'FAIL: extra replaced auto-detect'; exit 1; }
[ ! -e "$HOME/missing-extra" ] || { echo 'FAIL: created missing extra dir'; exit 1; }
bash "$REPO/uninstall.sh" >/dev/null 2>&1
hasnt "$TMP/ext dir" && hasnt "$HOME/.claude-a b" || { echo 'FAIL: uninstall ignored config'; exit 1; }
# GROKBOT_CLAUDE_DIRS in the config replaces auto-detect (with ~ and $HOME expanded) ...
mkdir -p "$HOME/only here"
printf '%s\n' 'GROKBOT_CLAUDE_DIRS=$HOME/only here:~/.claude-real' > "$CFG"
bash "$REPO/install.sh" >/dev/null 2>&1
has "$HOME/only here" && has "$HOME/.claude-real" || { echo 'FAIL: config GROKBOT_CLAUDE_DIRS not used'; exit 1; }
hasnt "$HOME/.claude-a b" || { echo 'FAIL: config override did not replace auto-detect'; exit 1; }
bash "$REPO/uninstall.sh" >/dev/null 2>&1
hasnt "$HOME/only here" && hasnt "$HOME/.claude-real" || { echo 'FAIL: uninstall ignored config override'; exit 1; }
# ... and a real environment variable beats the config file.
GROKBOT_CLAUDE_DIRS="$TMP/envdir" bash "$REPO/install.sh" >/dev/null 2>&1
has "$TMP/envdir" || { echo 'FAIL: env override not used'; exit 1; }
hasnt "$HOME/only here" && hasnt "$HOME/.claude-real" || { echo 'FAIL: config beat the environment'; exit 1; }
# A full override ignores GROKBOT_EXTRA_CLAUDE_DIRS from the config file.
printf 'GROKBOT_EXTRA_CLAUDE_DIRS=%s\n' "$TMP/ext dir" > "$CFG"
GROKBOT_CLAUDE_DIRS="$TMP/envdir" bash "$REPO/install.sh" >/dev/null 2>&1
hasnt "$TMP/ext dir" || { echo 'FAIL: extra dirs added to a full override'; exit 1; }
# The sourced parser itself: precedence, quoting, inline comments.
(
  . "$REPO/hooks/config-lib.sh"
  printf 'GROKBOT_STALL_MINUTES=12 # inline\nGROKBOT_STALE_SECONDS="300"\nGROKBOT_STATE_DIR='"'"'~/st ate'"'"'\n' > "$TMP/c"
  GROKBOT_STALE_SECONDS=99
  grokbot_load_config "$TMP/c"
  printf 'GROKBOT_CLAUDE_DIRS="~/only" # comment\nGROKBOT_STALL_MINUTES='"'"'3'"'"'   # c\nGROKBOT_STALE_SECONDS="x\n' > "$TMP/c2"
  unset GROKBOT_CLAUDE_DIRS GROKBOT_STALL_MINUTES GROKBOT_STALE_SECONDS
  grokbot_load_config "$TMP/c2"
  [ "$GROKBOT_CLAUDE_DIRS" = "$HOME/only" ] && [ "$GROKBOT_STALL_MINUTES" = 3 ] && [ -z "${GROKBOT_STALE_SECONDS:-}" ] || { echo "FAIL: quoted values ($GROKBOT_CLAUDE_DIRS $GROKBOT_STALL_MINUTES)"; exit 1; }
  unset GROKBOT_CLAUDE_DIRS GROKBOT_STALL_MINUTES GROKBOT_STATE_DIR
  GROKBOT_STALE_SECONDS=99
  grokbot_load_config "$TMP/c"
  [ "$GROKBOT_STALL_MINUTES" = 12 ] && [ "$GROKBOT_STALE_SECONDS" = 99 ] && [ "$GROKBOT_STATE_DIR" = "$HOME/st ate" ] || { echo "FAIL: parser ($GROKBOT_STALL_MINUTES $GROKBOT_STALE_SECONDS $GROKBOT_STATE_DIR)"; exit 1; }
) || exit 1
# --- Antigravity: <gemini dir>/config/hooks.json, an object keyed by hook name. Fresh HOME. ---
export HOME="$TMP/home3"
unset GROKBOT_ANTIGRAVITY_DIRS GROKBOT_EXTRA_ANTIGRAVITY_DIRS T3CODE_HOME
AGY_T3="$HOME/.t3/userdata/providers/antigravity"
mkdir -p "$HOME/.gemini/config" "$AGY_T3/p1" "$AGY_T3/p2/config" "$AGY_T3/p3/config" "$AGY_T3/p4/config" "$TMP/agyX" "$TMP/agyY"
echo '{"env":{"TOKEN":"sekret-agy"},"other-hook":{"PreInvocation":[{"type":"command","command":"echo hi","timeout":5}]},"keep":1}' > "$HOME/.gemini/config/hooks.json"
echo '{}' > "$AGY_T3/p2/config/hooks.json"
echo '{"theirs":{"Stop":[{"type":"command","command":"/x/.grokbot-hooks/notify.sh antigravity","timeout":15}]}}' > "$AGY_T3/p3/config/hooks.json"
printf '{ broken' > "$AGY_T3/p4/config/hooks.json"
agyc() { jq -r --arg ev "$2" '.["grokbot-t3-bridge"][$ev][]?.command' "$1"; }
OUT="$(bash "$REPO/install.sh" 2>&1)"
case "$OUT" in *sekret*) echo 'FAIL: installer printed hooks.json contents'; exit 1 ;; esac
case "$OUT" in *Antigravity:*) ;; *) echo 'FAIL: no Antigravity section'; exit 1 ;; esac
for f in "$HOME/.gemini/config/hooks.json" "$AGY_T3/p1/config/hooks.json" "$AGY_T3/p2/config/hooks.json"; do
  [ "$(agyc "$f" PreInvocation)" = "$HOME/.grokbot-hooks/notify.sh antigravity-start" ] || { echo "FAIL: PreInvocation in $f"; exit 1; }
  [ "$(agyc "$f" Stop)" = "$HOME/.grokbot-hooks/notify.sh antigravity" ] || { echo "FAIL: Stop in $f"; exit 1; }
  jq -e '.["grokbot-t3-bridge"] | .PreInvocation[0].type == "command" and .PreInvocation[0].timeout == 10 and .Stop[0].timeout == 15 and (keys | sort) == ["PreInvocation","Stop"]' "$f" >/dev/null || { echo "FAIL: handler shape in $f"; exit 1; }
  ! jq -e 'tostring | contains("PreToolUse")' "$f" >/dev/null || { echo "FAIL: PreToolUse registered in $f"; exit 1; }
done
[ "$(jq -r '.env.TOKEN, .keep, .["other-hook"].PreInvocation[0].command' "$HOME/.gemini/config/hooks.json" | tr '\n' ' ')" = 'sekret-agy 1 echo hi ' ] || { echo 'FAIL: other keys or hooks dropped from hooks.json'; exit 1; }
[ "$(find "$HOME/.gemini/config" -name 'hooks.json.bak-grokbot-*' | wc -l | tr -d ' ')" = 1 ] || { echo 'FAIL: hooks.json not backed up before the change'; exit 1; }
[ "$(find "$AGY_T3/p1" -name '*.bak-grokbot-*' | wc -l | tr -d ' ')" = 0 ] || { echo 'FAIL: backup of a file the installer just created'; exit 1; }
# p3 already runs the Stop handler under another hook name: only the missing PreInvocation is added.
[ "$(jq -r 'keys | join(",")' "$AGY_T3/p3/config/hooks.json")" = 'grokbot-t3-bridge,theirs' ] || { echo 'FAIL: p3 keys'; exit 1; }
[ "$(jq -c '.theirs' "$AGY_T3/p3/config/hooks.json")" = '{"Stop":[{"type":"command","command":"/x/.grokbot-hooks/notify.sh antigravity","timeout":15}]}' ] || { echo 'FAIL: existing handler of p3 changed'; exit 1; }
[ "$(jq -c '.["grokbot-t3-bridge"] | keys' "$AGY_T3/p3/config/hooks.json")" = '["PreInvocation"]' ] || { echo 'FAIL: p3 got a second Stop handler'; exit 1; }
[ "$(agyc "$AGY_T3/p3/config/hooks.json" PreInvocation)" = "$HOME/.grokbot-hooks/notify.sh antigravity-start" ] || { echo 'FAIL: p3 PreInvocation'; exit 1; }
[ "$(find "$AGY_T3/p3" -name '*.bak-grokbot-*' | wc -l | tr -d ' ')" = 1 ] || { echo 'FAIL: p3 not backed up before the change'; exit 1; }
[ "$(cat "$AGY_T3/p4/config/hooks.json")" = '{ broken' ] || { echo 'FAIL: invalid hooks.json modified'; exit 1; }
# Idempotent: a second run changes nothing and makes no new backup.
before="$(find "$HOME" -name '*.bak-grokbot-*' | wc -l | tr -d ' ')"
sum1="$(cat "$HOME/.gemini/config/hooks.json" "$AGY_T3"/*/config/hooks.json | shasum)"
bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(cat "$HOME/.gemini/config/hooks.json" "$AGY_T3"/*/config/hooks.json | shasum)" = "$sum1" ] || { echo 'FAIL: second run changed hooks.json'; exit 1; }
[ "$(find "$HOME" -name '*.bak-grokbot-*' | wc -l | tr -d ' ')" = "$before" ] || { echo 'FAIL: second run made backups'; exit 1; }
# A profile added later is picked up by the next run; T3CODE_HOME moves the glob.
mkdir -p "$AGY_T3/p5"
bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(agyc "$AGY_T3/p5/config/hooks.json" Stop)" = "$HOME/.grokbot-hooks/notify.sh antigravity" ] || { echo 'FAIL: new profile dir not picked up'; exit 1; }
mkdir -p "$TMP/t3home/userdata/providers/antigravity/q1"
T3CODE_HOME="$TMP/t3home" bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(agyc "$TMP/t3home/userdata/providers/antigravity/q1/config/hooks.json" Stop)" = "$HOME/.grokbot-hooks/notify.sh antigravity" ] || { echo 'FAIL: T3CODE_HOME ignored'; exit 1; }
# GROKBOT_ANTIGRAVITY_DIRS replaces the list (a missing dir is skipped, not created); the extra list and the config file add to it.
rm -rf "$AGY_T3/p5" "$TMP/t3home"
OUT="$(GROKBOT_ANTIGRAVITY_DIRS="$TMP/agyX:$TMP/nope" bash "$REPO/install.sh" 2>&1)"
[ "$(agyc "$TMP/agyX/config/hooks.json" Stop)" = "$HOME/.grokbot-hooks/notify.sh antigravity" ] || { echo 'FAIL: GROKBOT_ANTIGRAVITY_DIRS not used'; exit 1; }
[ ! -e "$TMP/nope" ] && case "$OUT" in *"$TMP/nope not found"*) ;; *) false ;; esac || { echo 'FAIL: missing Antigravity dir handling'; exit 1; }
printf 'GROKBOT_EXTRA_ANTIGRAVITY_DIRS=%s\n' "$TMP/agyY" > "$HOME/.grokbot-hooks/config"
bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(agyc "$TMP/agyY/config/hooks.json" Stop)" = "$HOME/.grokbot-hooks/notify.sh antigravity" ] || { echo 'FAIL: GROKBOT_EXTRA_ANTIGRAVITY_DIRS from config not used'; exit 1; }
# Each event on its own: a file with one of the two handlers gets the other, nothing else is overwritten.
mkdir -p "$TMP/z1/config" "$TMP/z2/config" "$TMP/z3/config" "$TMP/z4/config"
echo '{"grokbot-t3-bridge":{"Stop":[{"type":"command","command":"/h/.grokbot-hooks/notify.sh antigravity","timeout":15}]}}' > "$TMP/z1/config/hooks.json"
echo '{"custom":{"PreInvocation":[{"type":"command","command":"/h/.grokbot-hooks/notify.sh antigravity-start","timeout":10}]}}' > "$TMP/z2/config/hooks.json"
echo '{"grokbot-t3-bridge":{"Stop":[{"type":"command","command":"echo mine"}],"Other":[{"type":"command","command":"echo other"}]},"keep":{"x":1}}' > "$TMP/z3/config/hooks.json"
# antigravity-start under Stop is not a Stop handler: it must not stop the real one from being added.
echo '{"odd":{"Stop":[{"type":"command","command":"/h/.grokbot-hooks/notify.sh antigravity-start"}]}}' > "$TMP/z4/config/hooks.json"
Z="$TMP/z1:$TMP/z2:$TMP/z3:$TMP/z4"
GROKBOT_ANTIGRAVITY_DIRS="$Z" bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(jq -c '.["grokbot-t3-bridge"] | [(.Stop | length), (.PreInvocation | length)]' "$TMP/z1/config/hooks.json")" = '[1,1]' ] || { echo 'FAIL: Stop-only file did not get PreInvocation (or got a second Stop)'; exit 1; }
[ "$(agyc "$TMP/z1/config/hooks.json" PreInvocation)" = "$HOME/.grokbot-hooks/notify.sh antigravity-start" ] || { echo 'FAIL: z1 PreInvocation command'; exit 1; }
[ "$(jq -c '.["grokbot-t3-bridge"] | [(.Stop | length), has("PreInvocation")]' "$TMP/z2/config/hooks.json")" = '[1,false]' ] || { echo 'FAIL: PreInvocation-only file did not get Stop'; exit 1; }
[ "$(jq -c '.custom.PreInvocation | length' "$TMP/z2/config/hooks.json")" = 1 ] || { echo 'FAIL: z2 existing handler changed'; exit 1; }
[ "$(jq -r '.["grokbot-t3-bridge"].Stop[] | .command' "$TMP/z3/config/hooks.json" | tr '\n' ' ')" = "echo mine $HOME/.grokbot-hooks/notify.sh antigravity " ] || { echo 'FAIL: foreign Stop handler lost or not first'; exit 1; }
[ "$(jq -r '.["grokbot-t3-bridge"].Other[0].command, (.["grokbot-t3-bridge"].PreInvocation | length), .keep.x' "$TMP/z3/config/hooks.json" | tr '\n' ' ')" = 'echo other 1 1 ' ] || { echo 'FAIL: z3 other events or keys changed'; exit 1; }
[ "$(jq -r '.["grokbot-t3-bridge"].Stop[0].command' "$TMP/z4/config/hooks.json")" = "$HOME/.grokbot-hooks/notify.sh antigravity" ] || { echo 'FAIL: antigravity-start counted as a Stop handler'; exit 1; }
[ "$(find "$TMP"/z[1-4] -name '*.bak-grokbot-*' | wc -l | tr -d ' ')" = 4 ] || { echo 'FAIL: backups for the changed z files'; exit 1; }
sumz="$(cat "$TMP"/z[1-4]/config/hooks.json | shasum)"
GROKBOT_ANTIGRAVITY_DIRS="$Z" bash "$REPO/install.sh" >/dev/null 2>&1
[ "$(cat "$TMP"/z[1-4]/config/hooks.json | shasum)" = "$sumz" ] || { echo 'FAIL: second run changed the per-event files'; exit 1; }
[ "$(find "$TMP"/z[1-4] -name '*.bak-grokbot-*' | wc -l | tr -d ' ')" = 4 ] || { echo 'FAIL: second run made backups for the per-event files'; exit 1; }
# A grokbot-t3-bridge entry of the wrong shape is left alone, with a warning.
echo '{"grokbot-t3-bridge":"x"}' > "$TMP/z4/config/hooks.json"
OUT="$(GROKBOT_ANTIGRAVITY_DIRS="$TMP/z4" bash "$REPO/install.sh" 2>&1)"
[ "$(cat "$TMP/z4/config/hooks.json")" = '{"grokbot-t3-bridge":"x"}' ] && case "$OUT" in *"not an object of handler lists"*) ;; *) false ;; esac || { echo 'FAIL: odd grokbot-t3-bridge entry'; exit 1; }
rm -rf "$TMP"/z[1-4]
# Uninstall removes ours and only ours: another handler under the same event and other hook names stay.
jq '.["grokbot-t3-bridge"].Stop += [{type:"command",command:"echo mine"}]' "$AGY_T3/p2/config/hooks.json" > "$TMP/p2.json" && cp "$TMP/p2.json" "$AGY_T3/p2/config/hooks.json"
echo '{"keepempty":{},"x":{"Stop":[]}}' > "$TMP/agyX/config/hooks.json"
jq -s '.[0] * .[1]' "$TMP/agyX/config/hooks.json" "$AGY_T3/p1/config/hooks.json" > "$TMP/agyX.json" && cp "$TMP/agyX.json" "$TMP/agyX/config/hooks.json"
bash "$REPO/uninstall.sh" >/dev/null 2>&1
GROKBOT_ANTIGRAVITY_DIRS="$TMP/agyX" bash "$REPO/uninstall.sh" >/dev/null 2>&1
for f in "$HOME/.gemini/config/hooks.json" "$AGY_T3/p1/config/hooks.json" "$AGY_T3/p2/config/hooks.json" "$TMP/agyY/config/hooks.json" "$TMP/agyX/config/hooks.json"; do
  ! grep -q 'grokbot-hooks/notify.sh' "$f" || { echo "FAIL: our hook left in $f"; exit 1; }
done
[ "$(jq -r '.env.TOKEN, .keep, .["other-hook"].PreInvocation[0].command, (has("grokbot-t3-bridge") | tostring)' "$HOME/.gemini/config/hooks.json" | tr '\n' ' ')" = 'sekret-agy 1 echo hi false ' ] || { echo 'FAIL: uninstall damaged other keys, or left an empty hook name'; exit 1; }
[ "$(jq -c . "$AGY_T3/p1/config/hooks.json")" = '{}' ] || { echo 'FAIL: uninstall left an empty entry'; exit 1; }
[ "$(jq -r '.["grokbot-t3-bridge"] as $g | ($g | keys | join(",")), $g.Stop[0].command' "$AGY_T3/p2/config/hooks.json" | tr '\n' ' ')" = 'Stop echo mine ' ] || { echo 'FAIL: uninstall dropped a foreign handler'; exit 1; }
[ "$(jq -c 'has("keepempty"), has("x")' "$TMP/agyX/config/hooks.json" | tr '\n' ' ')" = 'true true ' ] || { echo 'FAIL: uninstall dropped entries that were empty before'; exit 1; }
[ "$(jq -c . "$AGY_T3/p3/config/hooks.json")" = '{}' ] || { echo 'FAIL: uninstall left a handler that runs notify.sh under another hook name'; exit 1; }
printf 'PASS: installer auto-detects Claude config dirs, honours GROKBOT_CLAUDE_DIRS and the config file (env > file), merges Notification/Stop into all Claude config dirs, Codex PermissionRequest, no secrets printed, idempotent, invalid JSON skipped, uninstall; Antigravity hooks.json merge (profile dirs, overrides, idempotent, uninstall)\n'
