#!/bin/bash
# shellcheck disable=SC2016 # Single-quoted expressions are jq programs.
# Actionable Stop notifications, approval-prompt pings (claude-notify; an unmarked sub-thread is routed
# to its parent thread's bot; codex-permission only writes a local log line), a sweep over T3's pending approvals,
# turn-start bookkeeping (claude-start, codex-start, antigravity-start; sends nothing) and --sweep, which
# checks saved worktrees for stalls (a dead turn, no harness, or a running harness gone quiet). The sweep
# also reports T3 runs that failed without any hook firing (sweep_runs).
# Antigravity (agy) Stop and PreInvocation hooks (antigravity, antigravity-start) must print a JSON object:
# they print {} and nothing else, on every way out.
HARNESS="${1:-unknown}"
DIR="${GROKBOT_HOOKS_DIR:-$HOME/.grokbot-hooks}"
# Antigravity treats anything but a JSON object on stdout as a failed hook. The EXIT trap is not
# inherited by the background subshells below, so the object is printed exactly once, by this process.
# PreInvocation fires before every model call and blocks agy, so after the first call of a turn
# (invocationNum other than 0) leave at once, before the config is read or any state is touched.
INPUT_READ=
case "$HARNESS" in
  antigravity|antigravity-start)
    trap 'printf "{}\n"' EXIT
    INPUT="$(cat 2>/dev/null)"; INPUT_READ=1
    if [ "$HARNESS" = antigravity-start ]; then
      _agy_n="$(printf '%s' "$INPUT" | "$(command -v jq 2>/dev/null || echo /usr/bin/jq)" -r '.invocationNum | numbers' 2>/dev/null)"
      # Only a numeric 0: a missing or odd value must not move the turn start (and the dead-turn clock).
      [ "$_agy_n" = 0 ] || exit 0
    fi ;;
esac
[ "$HARNESS" = --doctor ] || [ -d "$DIR" ] || exit 0  # not installed
# Codex PermissionRequest (codex-permission): write one local log line and stop. In T3 this hook also
# fires for requests that T3 or Codex then approves itself (Auto mode, MCP tools such as
# mcp__t3_code_direct__delegate_task), so an instant ping was mostly noise. Nothing is sent: no webhook,
# no OpenBot, no Atoll, no thread registry or T3 lookup, no state files. A request that really waits for
# a human in T3 is still reported by the pending-approvals sweep (sweep_approvals). The log line holds
# only the tool name and the T3 thread id, never the command or its arguments.
if [ "$HARNESS" = codex-permission ]; then
  umask 077
  INPUT="$(cat 2>/dev/null)"
  _tool="$(printf '%s' "$INPUT" | "$(command -v jq 2>/dev/null || echo /usr/bin/jq)" -r '.tool_name | strings' 2>/dev/null \
    | head -n 1 | tr -cd 'A-Za-z0-9_.:-' | head -c 120)"
  _thread="$(printf '%s' "${T3CODE_THREAD_ID:-}" | tr -cd 'A-Za-z0-9_-' | head -c 80)"
  echo "$(date '+%Y-%m-%dT%H:%M:%S%z') codex-permission local-only tool=${_tool:-none} thread=${_thread:-none}" \
    >> "$DIR/notify.log" 2>/dev/null
  exit 0
fi
# Optional local config ($DIR/config, KEY=value lines, parsed and never sourced). Real environment
# variables win over it. Also read for --sweep under launchd, which has no shell profile.
# config-lib.sh is installed next to this script; without it only environment variables apply.
# shellcheck source=hooks/config-lib.sh
[ ! -f "$DIR/config-lib.sh" ] || { . "$DIR/config-lib.sh" && grokbot_load_config "$DIR/config"; } || true
STATE="${GROKBOT_STATE_DIR:-$DIR/state}"
STALE="${GROKBOT_STALE_SECONDS:-7200}"
case "$STALE" in *[!0-9]*|'') STALE=7200 ;; esac
STALL_MINUTES="${GROKBOT_STALL_MINUTES:-45}"
case "$STALL_MINUTES" in *[!0-9]*|'') STALL_MINUTES=45 ;; esac
# Minutes a request may wait in T3 (a pending approval or question) before the sweep pings. 0 = never.
APPROVAL_MINUTES="${GROKBOT_APPROVAL_MINUTES:-3}"
case "$APPROVAL_MINUTES" in *[!0-9]*|'') APPROVAL_MINUTES=3 ;; esac
APPROVAL_MINUTES=$((10#$APPROVAL_MINUTES))
LOG="$DIR/notify.log"
MAP="$DIR/markers.tsv"   # worktree<TAB>bot, so a removed or switched worktree can still be reported
umask 077                # anything this script creates (log, map) is private to the user
# launchd's PATH has no /usr/sbin, where macOS keeps lsof. Without it harness_running cannot
# tell and the sweep silently skips every stall ping while a harness process exists.
PATH="$PATH:/usr/sbin:/sbin"

# Thread id from the harness environment: T3 sets T3CODE_THREAD_ID for Claude Code sessions. The
# sweep workers inherit it from the hook that started them, so only the current worktree may use it.
REG_ENV_THREAD="${T3CODE_THREAD_ID:-}"

# Prefer jq from PATH, fall back to /usr/bin/jq. Hooks often run with a minimal PATH.
JQ="$(command -v jq 2>/dev/null || echo /usr/bin/jq)"

check_broken_hook_file() {
  local file="$1" selector="$2" path check_path
  local tail='| select(contains("grokbot-hooks/notify.sh")) | capture("^\\s*(?:\"(?<p1>[^\"]*grokbot-hooks/notify\\.sh)\"|\u0027(?<p2>[^\u0027]*grokbot-hooks/notify\\.sh)\u0027|(?<p3>\\S*grokbot-hooks/notify\\.sh))(?:\\s|$)")? | (.p1 // .p2 // .p3)] | unique[]'
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    case "$path" in '~/'*) check_path="$HOME/${path#\~/}" ;; *) check_path="$path" ;; esac
    if [ ! -f "$check_path" ] || [ ! -x "$check_path" ]; then
      printf '%s\t%s\n' "$file" "$path"
    fi
  done < <("$JQ" -r "[$selector $tail" "$file" 2>/dev/null || true)
}

check_broken_hooks() {
  local dir file base seen real
  local -a cc_files=() agy_files=()

  [ ! -f "$HOME/.codex/hooks.json" ] || cc_files+=("$HOME/.codex/hooks.json")

  if type grokbot_resolve_claude_dirs >/dev/null 2>&1; then
    grokbot_resolve_claude_dirs
  else
    CLAUDE_DIRS=()
    seen=$'\n'
    for dir in "$HOME/.claude" "${CLAUDE_CONFIG_DIR:-}"; do
      dir="${dir%/}"
      [ -n "$dir" ] && [ -d "$dir" ] || continue
      real="$(cd -P -- "$dir" 2>/dev/null && pwd -P)" || continue
      case "$seen" in *$'\n'"$real"$'\n'*) continue ;; esac
      seen="$seen$real"$'\n'
      CLAUDE_DIRS+=("$dir")
    done
    for dir in "$HOME"/.claude-*; do
      [ -d "$dir" ] && [ ! -L "$dir" ] && [ -f "$dir/settings.json" ] || continue
      base="${dir##*/}"
      case "$base" in *.bak*|*.backup*|*.old|*.orig|*~) continue ;; esac
      real="$(cd -P -- "$dir" 2>/dev/null && pwd -P)" || continue
      case "$seen" in *$'\n'"$real"$'\n'*) continue ;; esac
      seen="$seen$real"$'\n'
      CLAUDE_DIRS+=("$dir")
    done
  fi
  for dir in ${CLAUDE_DIRS[@]+"${CLAUDE_DIRS[@]}"}; do
    [ -f "$dir/settings.json" ] && cc_files+=("$dir/settings.json")
  done

  if type grokbot_resolve_antigravity_dirs >/dev/null 2>&1; then
    grokbot_resolve_antigravity_dirs
  else
    ANTIGRAVITY_DIRS=()
    seen=$'\n'
    for dir in "$HOME/.gemini" "${T3CODE_HOME:-$HOME/.t3}"/userdata/providers/antigravity/*/; do
      dir="${dir%/}"
      [ -n "$dir" ] && [ -d "$dir" ] || continue
      real="$(cd -P -- "$dir" 2>/dev/null && pwd -P)" || continue
      case "$seen" in *$'\n'"$real"$'\n'*) continue ;; esac
      seen="$seen$real"$'\n'
      ANTIGRAVITY_DIRS+=("$dir")
    done
  fi
  for dir in ${ANTIGRAVITY_DIRS[@]+"${ANTIGRAVITY_DIRS[@]}"}; do
    [ -f "$dir/config/hooks.json" ] && agy_files+=("$dir/config/hooks.json")
  done

  for file in ${cc_files[@]+"${cc_files[@]}"}; do
    check_broken_hook_file "$file" '.hooks // {} | objects | to_entries[] | .value[]? | objects | .hooks[]? | objects | .command? | strings'
  done
  for file in ${agy_files[@]+"${agy_files[@]}"}; do
    check_broken_hook_file "$file" '.[]? | objects | .[]? | arrays | .[] | objects | .command? | strings'
  done
}

if [ "$HARNESS" = --doctor ]; then
  _broken="$(check_broken_hooks)"
  if [ -n "$_broken" ]; then
    while IFS=$'\t' read -r _file _path; do
      [ -n "$_file" ] && [ -n "$_path" ] || continue
      printf 'hooks-broken %s %s\n' "$_file" "$_path"
    done <<< "$_broken"
    exit 1
  fi
  exit 0
fi

# Marker and status files, first match wins:
#   marker: .t3-callback (bot name), .atoll ({"agent":"name","issue":"AP-1"})
#   status: .t3-status, .atoll-status
# A worktree whose `.atoll` is a folder (Atoll CLI context) keeps that marker in `.atoll/marker.json`.
# The Atoll issue always comes from `.atoll`.
atoll_marker_file() {
  if [ -d "$1/.atoll" ]; then
    [ ! -f "$1/.atoll/marker.json" ] || printf '%s' "$1/.atoll/marker.json"
  elif [ -f "$1/.atoll" ]; then
    printf '%s' "$1/.atoll"
  fi
}
marker_file() {
  local f
  [ ! -f "$1/.t3-callback" ] || { printf '%s' "$1/.t3-callback"; return; }
  f="$(atoll_marker_file "$1")"
  if [ -n "$f" ] && [ -n "$("$JQ" -r '.agent | strings' "$f" 2>/dev/null)" ]; then
    printf '%s' "$f"
  fi
}
has_marker() { [ -n "$(marker_file "$1")" ]; }
# Bot name is sanitised so it can only ever point at a file inside $DIR.
marker_bot() {
  local f
  f="$(marker_file "$1")"
  case "$f" in
    '') ;;
    */.t3-callback) head -n1 "$f" 2>/dev/null | tr -cd 'a-z0-9_-' ;;
    *) "$JQ" -r '.agent | strings' "$f" 2>/dev/null | head -n1 | tr -cd 'a-z0-9_-' ;;
  esac
}
marker_issue() {
  local f
  f="$(atoll_marker_file "$1")"
  [ -z "$f" ] || "$JQ" -r '.issue | strings' "$f" 2>/dev/null | head -n1 | tr -cd 'A-Za-z0-9#-' | head -c 64
}
status_file() {
  if [ -f "$1/.t3-status" ]; then printf '%s' "$1/.t3-status"
  elif [ -f "$1/.atoll-status" ]; then printf '%s' "$1/.atoll-status"
  else printf '%s' "$1/.t3-status"; fi
}

# Atoll (docs/atoll.md). Optional: without atoll-lib.sh next to this script every ping goes direct.
# shellcheck source=hooks/atoll-lib.sh
[ ! -f "$DIR/atoll-lib.sh" ] || . "$DIR/atoll-lib.sh" || true
if ! type atoll_mode >/dev/null 2>&1; then
  atoll_mode() { printf off; }; atoll_replay() { :; }; atoll_record() { :; }
fi

# Thread registry (threads.sqlite). Optional: without registry-lib.sh next to this script the
# payload simply has no thread fields. Every registry call is best effort and never blocks a ping.
# shellcheck source=hooks/registry-lib.sh
if [ -f "$DIR/registry-lib.sh" ]; then
  . "$DIR/registry-lib.sh" || true
fi
if ! type registry_record >/dev/null 2>&1; then
  registry_record() { :; }; registry_resolve() { :; }; registry_refresh() { :; }
  registry_load_thread() { THREAD_ID=; THREAD_TITLE=; PROJECT_ID=; THREAD_SOURCE=; }
  registry_summary() { SUMMARY_JSON='[]'; SUMMARY_MORE=0; }
  registry_route() { return 1; }; registry_pending_requests() { :; }
  registry_failed_runs() { return 1; }; registry_thread_bot() { return 1; }; registry_thread_brief_bot() { return 2; }
fi

# Keep the log bounded: one rotation at about 1 MB. no-marker lines are logged on every
# turn of your own sessions too, so this stops them piling up forever.
if [ -f "$LOG" ] && [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
  mv -f "$LOG" "$LOG.1" 2>/dev/null
fi

# route_reset: clear how the current ping was routed (ROUTE: marker, map, parent or project) and the
# sub-thread/parent fields that only a routed ping has.
route_reset() {
  ROUTE=; ROUTE_BOT=; SUB_ID=; SUB_TITLE=; SUB_ROOT=; PARENT_ID=; PARENT_TITLE=; PARENT_ROOT=
}

# record_only: tell Atoll about a turn end that the bot is not pinged for. Sweeps repeat the same
# status many times, so only a real turn end counts.
record_only() {
  [ "$HARNESS" != sweep ] && has_marker "$ROOT" || return 0
  BRANCH="$(git -C "$ROOT" branch --show-current 2>/dev/null)"
  atoll_record
  return 0
}

# post: POST the payload built from the globals BOT ROOT HARNESS BRANCH STATUS LAST TS SESSION
# TRANSCRIPT SESSION_CWD ROUTE SUB_* PARENT_*, plus the registry's thread fields. Returns 0 on HTTP 2xx
# (200 or 202 in OpenBot mode), 1 on failure, 2 when the bot has no usable webhook. Every ping type
# (turn end, approval, sweep, routed sub-thread) goes through here, so both modes cover all of them.
# The bot's env file picks the mode: GROKBOT_WEBHOOK_MODE unset or "grokbot" posts the bare payload
# with the Authorization header; "openbot" posts it signed (see post_openbot). Anything else is refused.
# The signing secret is cleared after every send and is never exported or put on a command line.
post() {
  local rc mode
  mode="$(atoll_mode "$BOT")"
  if [ "$mode" = off ]; then
    post_once ""
  else
    post_atoll "$mode"
  fi
  rc=$?
  GROKBOT_WEBHOOK_SECRET=
  return "$rc"
}

# Record stall attempts only once a payload and a destination are available.
# At most one request per revision, even on HTTP failure or worker crash.
mark_stall_attempt() {
  if [ "$HARNESS" = sweep ] && [[ "$STATUS" = stalled\ * ]] && [ -z "${NO_STALL_MARK:-}" ]; then
    touch "$STATE/$KEY.stalled" || return 1
    # A dead turn is reported once per turn start, whatever happens to the status file.
    [ -z "${TURN_DEAD:-}" ] || write_epoch "$STATE/$KEY.turndead" "$TURN_START" || return 1
  fi
}

# post_openbot <payload json>: sign and send one OpenBot callback. Sets HTTP and RESULT.
# hooks/openbot-sign.py gets the secret, the URL and the payload on stdin and prints a curl config
# (URL, headers with the signature, body); curl reads that config from stdin as well, so neither the
# secret, the URL nor the signature is ever in a process argument. One quick retry on 503 (host busy
# or offline) with the same delivery id, so a retry of a delivered event is a duplicate, not a second one.
post_openbot() {
  local cfg rc
  local signer="$DIR/openbot-sign.py"
  local python
  python="$(command -v python3 2>/dev/null || echo /usr/bin/python3)"
  HTTP=000; RESULT=1
  [ -f "$signer" ] && [ -x "$python" ] || { echo "$TS $BOT webhook openbot-no-signer" >> "$LOG"; return 1; }
  cfg="$(printf '%s\n%s\n%s' "$GROKBOT_WEBHOOK_SECRET" "$GROKBOT_WEBHOOK_URL" "$1" | "$python" -I "$signer" 2>/dev/null)"
  rc=$?
  if [ "$rc" -ne 0 ] || [ -z "$cfg" ]; then
    echo "$TS $BOT webhook openbot-sign-failed rc=$rc" >> "$LOG"
    return 1
  fi
  # -q: no ~/.curlrc (it could add tracing or headers). Errors go nowhere: they can contain the URL.
  HTTP="$(printf '%s\n' "$cfg" | curl -q -sS -m 10 -K - 2>/dev/null)"
  RESULT=$?
  if [ "$RESULT" -eq 0 ] && [ "$HTTP" = 503 ]; then
    sleep 1
    HTTP="$(printf '%s\n' "$cfg" | curl -q -sS -m 10 -K - 2>/dev/null)"
    RESULT=$?
    echo "$TS $BOT webhook openbot-retry-503" >> "$LOG"
  fi
  return 0
}

# post_once <Atoll event id or "">: the direct post. With an id, the body carries
# atoll.event_id, the same id as Atoll's own delivery, so a receiver can drop the repeat.
post_once() {
  local env="$DIR/$BOT.env" body http result mode event_id="${1:-}"
  [ -f "$env" ] || return 2
  GROKBOT_WEBHOOK_URL=
  GROKBOT_WEBHOOK_AUTH=
  GROKBOT_WEBHOOK_MODE=
  GROKBOT_WEBHOOK_SECRET=
  # Even if the shell or the env file exports them, children (jq, git, curl, python3) must not inherit them.
  export -n GROKBOT_WEBHOOK_URL GROKBOT_WEBHOOK_AUTH GROKBOT_WEBHOOK_SECRET
  # shellcheck disable=SC1090
  . "$env"
  export -n GROKBOT_WEBHOOK_URL GROKBOT_WEBHOOK_AUTH GROKBOT_WEBHOOK_SECRET
  [ -n "$GROKBOT_WEBHOOK_URL" ] || return 2
  mode="${GROKBOT_WEBHOOK_MODE:-grokbot}"
  case "$mode" in
    grokbot) ;;
    openbot)
      [ -n "$GROKBOT_WEBHOOK_SECRET" ] || { echo "$TS $BOT webhook openbot-no-secret" >> "$LOG"; return 2; } ;;
    *) echo "$TS $BOT webhook unknown-mode" >> "$LOG"; return 2 ;;  # explicit modes only, never guessed
  esac
  registry_load_thread "$ROOT"
  registry_summary "$BOT"
  body="$("$JQ" -n --arg bot "$BOT" --arg harness "$HARNESS" --arg worktree "$ROOT" \
    --arg branch "$BRANCH" --arg status "$STATUS" --arg last "$LAST" --arg ts "$TS" \
    --arg session "$SESSION" --arg transcript "$TRANSCRIPT" --arg cwd "$SESSION_CWD" \
    --arg thread_id "${THREAD_ID:-}" --arg thread_title "${THREAD_TITLE:-}" --arg project_id "${PROJECT_ID:-}" \
    --arg thread_source "${THREAD_SOURCE:-}" --arg route "${ROUTE:-}" --arg sub_thread_id "${SUB_ID:-}" --arg sub_thread_title "${SUB_TITLE:-}" \
    --arg parent_thread_id "${PARENT_ID:-}" --arg parent_thread_title "${PARENT_TITLE:-}" --arg parent_worktree "${PARENT_ROOT:-}" \
    --argjson open_threads "${SUMMARY_JSON:-[]}" --argjson open_more "${SUMMARY_MORE:-0}" --arg event_id "$event_id" \
    '{event:"t3_turn_ended",bot:$bot,harness:$harness,worktree:$worktree,branch:$branch,status:$status,last_message:$last,ended_at:$ts,cwd:$cwd,session_id:$session,transcript_path:$transcript,thread_id:$thread_id,thread_title:$thread_title,project_id:$project_id,thread_source:$thread_source,route:$route,sub_thread_id:$sub_thread_id,sub_thread_title:$sub_thread_title,parent_thread_id:$parent_thread_id,parent_thread_title:$parent_thread_title,parent_worktree:$parent_worktree,my_open_threads:$open_threads,my_open_threads_more:$open_more} + (if $event_id == "" then {} else {atoll:{event_id:$event_id}} end)')" || return 1
  mark_stall_attempt || return 1
  if [ "$mode" = openbot ]; then
    post_openbot "$body" || return 1
    echo "$TS $BOT webhook http=$HTTP result=$RESULT mode=openbot" >> "$LOG"
    # Accepted (202) or already delivered (200). Other 2xx codes are not part of the contract.
    [ "$RESULT" -eq 0 ] && { [ "$HTTP" = 200 ] || [ "$HTTP" = 202 ]; }
    return
  fi
  # Never log curl diagnostics: they can contain a secret URL.
  http="$(curl -sS -m 10 -X POST "$GROKBOT_WEBHOOK_URL" -H 'Content-Type: application/json' \
    ${GROKBOT_WEBHOOK_AUTH:+-H "Authorization: $GROKBOT_WEBHOOK_AUTH"} \
    --data "$body" -o /dev/null -w '%{http_code}' 2>/dev/null)"
  result=$?
  echo "$TS $BOT webhook http=$http result=$result" >> "$LOG"
  [ "$result" -eq 0 ] && [[ "$http" = 2?? ]]
}

# hook_us: sets GROKBOT_HOOK_US, the time now in microseconds. Turn starts and ends are compared
# at this resolution, so a start and its Stop in the same second still order correctly.
hook_us() {
  GROKBOT_HOOK_US="$(perl -MTime::HiRes=time -e 'printf "%d", time * 1000000' 2>/dev/null)"
  case "$GROKBOT_HOOK_US" in *[!0-9]*|'') GROKBOT_HOOK_US="$(date +%s)000000" ;; esac
  export GROKBOT_HOOK_US
}

# write_epoch <file> <number>: atomic one-line write.
write_epoch() {
  printf '%s\n' "$2" > "$1.tmp.$$" && mv -f "$1.tmp.$$" "$1"
}

state_key() {
  printf '%s' "$1" | shasum -a 256 | awk '{print $1}'
}

# Turn bookkeeping, one pair of files per worktree in $STATE (epoch microseconds):
#   <key>.turn_started  written by the turn-start hook (UserPromptSubmit)
#   <key>.turn_ended    written by the Stop hook
# A turn is open when it started after the last end. turn_open <key> sets TURN_START.
turn_open() {
  local s e
  s="$(cat "$STATE/$1.turn_started" 2>/dev/null)"
  e="$(cat "$STATE/$1.turn_ended" 2>/dev/null)"
  case "$s" in *[!0-9]*|'') return 1 ;; esac
  case "$e" in *[!0-9]*|'') e=0 ;; esac
  [ "$s" -gt "$e" ] || return 1
  TURN_START="$s"
}

# A T3 worktree: the harness has T3CODE_THREAD_ID, or the path is under T3's worktrees directory.
is_t3_worktree() {
  [ -z "$REG_ENV_THREAD" ] || return 0
  case "$1" in "${T3CODE_HOME:-$HOME/.t3}/worktrees/"*) return 0 ;; esac
  return 1
}

# ensure_marker <worktree> <bot>: record or refresh worktree -> bot. Exact match on the path column,
# one line per worktree, newest last, capped at 500 entries. Skipped when the line is already there.
ensure_marker() {
  local root="$1" bot="$2" tmp
  if [ -n "$bot" ] && ! awk -F'\t' -v r="$root" -v b="$bot" '$1==r && $2==b {f=1} END{exit !f}' "$MAP" 2>/dev/null; then
    tmp="$(mktemp "$DIR/markers.XXXXXX" 2>/dev/null)" && {
      { awk -F'\t' -v r="$root" '$1!=r' "$MAP" 2>/dev/null; printf '%s\t%s\n' "$root" "$bot"; } | tail -n 500 > "$tmp" \
        && chmod 600 "$tmp" && mv -f "$tmp" "$MAP"
      rm -f "$tmp" 2>/dev/null
    }
  fi
}

# --- Missing worktrees: was the removal intentional? ------------------------------------------------
# Once a worktree is gone its branch and repository cannot be asked, so every sighting of a marked
# worktree stores them: $STATE/<key>.git holds the git common dir, HEAD and branch, one per line.
WM_CHECKS=0; WM_DEADLINE=; WM_GH_HUNG=   # per run: limits on what one sweep spends on removed worktrees
remember_git() {
  local out common sha branch key
  out="$(git -C "$1" rev-parse --git-common-dir HEAD --abbrev-ref HEAD 2>/dev/null)" || return 0
  { IFS= read -r common; IFS= read -r sha; IFS= read -r branch; } <<< "$out"
  case "$common" in /*) ;; *) common="$(cd "$1" 2>/dev/null && cd "$common" 2>/dev/null && pwd -P)" ;; esac
  [ "$branch" != HEAD ] || branch=   # detached
  [ -n "$common" ] && mkdir -p "$STATE" 2>/dev/null || return 0
  key="$(state_key "$1")"
  printf '%s\n%s\n%s\n' "$common" "$sha" "$branch" > "$STATE/$key.git.$$" && mv -f "$STATE/$key.git.$$" "$STATE/$key.git"
  rm -f "$STATE/$key.wm-checked" "$STATE/$key.wm-deferred"
}

# run_limited <seconds> <command...>: kills the command after the limit (exit 142). The command runs
# as a child and gets SIGKILL, because gh (Go) ignores the SIGALRM that a bare `alarm; exec` sends.
run_limited() {
  perl -e 'my $s = shift; my $p = fork; defined $p or exit 127;
    if (!$p) { exec @ARGV; exit 127 }
    local $SIG{ALRM} = sub { kill "KILL", $p; waitpid $p, 0; exit 142 };
    alarm $s; waitpid $p, 0; exit($? ? ($? >> 8 || 1) : 0)' "$@"
}

# branch_merged <git common dir> <tip> <default branch> <last seen commit>: the tip is in main (or master, or origin's default branch)
# and came in from the side. A tip on main's own first-parent line is not counted: a new branch with
# no commits of its own looks exactly like that. The commit the hook last saw must be covered too: a
# branch reset or rebased away from it says nothing about that work.
branch_merged() {
  local ref
  for ref in "refs/remotes/origin/$3" refs/remotes/origin/main refs/remotes/origin/master \
             "refs/heads/$3" refs/heads/main refs/heads/master; do
    git --git-dir="$1" rev-parse -q --verify "$ref" >/dev/null 2>&1 || continue
    git --git-dir="$1" merge-base --is-ancestor "$2" "$ref" 2>/dev/null || continue
    [ -z "$4" ] || git --git-dir="$1" merge-base --is-ancestor "$4" "$2" 2>/dev/null ||
      git --git-dir="$1" merge-base --is-ancestor "$4" "$ref" 2>/dev/null || continue
    git --git-dir="$1" rev-list --first-parent "$ref" 2>/dev/null | grep -qx "$2" || return 0
  done
  return 1
}

# pr_contains <git common dir> <PR head> <commit>
pr_contains() {
  [ -z "$3" ] || [ "$2" = "$3" ] || git --git-dir="$1" merge-base --is-ancestor "$3" "$2" 2>/dev/null
}

# pr_finished <git common dir> <branch> <tip> <last seen commit>: 0 when gh shows a merged or closed PR
# that contains both commits and no open PR for the branch; 1 when not; also 1 when gh is missing, fails or hangs.
pr_finished() {
  local dir="$1" out rc oids oid
  command -v gh >/dev/null 2>&1 || return 1
  [ -z "${WM_GH_HUNG:-}" ] || return 1
  [ "${dir##*/}" != .git ] || dir="${dir%/.git}"
  out="$(cd "$dir" 2>/dev/null && GH_PROMPT_DISABLED=1 run_limited 10 gh pr list --head "$2" --state all --limit 30 \
    --json state,headRefOid,isCrossRepository 2>/dev/null </dev/null)"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    [ "$rc" -ne 142 ] || WM_GH_HUNG=1   # do not hold the sweep lock again in this run
    echo "$TS $BOT worktree_missing gh-failed rc=$rc $ROOT" >> "$LOG"
    return 1
  fi
  # A fork's branch of the same name is someone else's.
  oids="$(printf '%s' "$out" | "$JQ" -r '[.[] | select(.isCrossRepository | not)]
    | if any(.[]; .state == "OPEN") then empty else .[] | select(.state == "MERGED" or .state == "CLOSED") | .headRefOid end' 2>/dev/null)"
  # An old PR under a reused branch name does not cover newer commits.
  for oid in $oids; do
    pr_contains "$1" "$oid" "$3" && pr_contains "$1" "$oid" "$4" && return 0
  done
  return 1
}

# drop_worktree <reason>: forget ROOT without telling the bot.
drop_worktree() {
  local tmp
  tmp="$(mktemp "$DIR/markers.XXXXXX" 2>/dev/null)" || return 1
  awk -F'\t' -v r="$ROOT" '$1!=r' "$MAP" > "$tmp" && chmod 600 "$tmp" && mv -f "$tmp" "$MAP" || { rm -f "$tmp"; return 1; }
  ! type reg_mark_removed >/dev/null 2>&1 || ! registry_init || reg_mark_removed "$ROOT"
  rm -f "$STATE/$KEY".{json,observed,stalled,waiting,git,wm-checked,wm-deferred,turn_started,turn_ended,turndead,transcript,end_sent,dead_sent}
  echo "$TS $BOT worktree_missing dropped ($1) $ROOT" >> "$LOG"
}

# A turn that started less than a day ago and has not ended.
turn_running() {
  turn_open "$1" && [ "$(($(date +%s) - TURN_START / 1000000))" -lt 86400 ]
}

# settle_missing: the sweep found that the directory ROOT is gone. Returns 0 when nothing must be
# sent (intentional removal: entry dropped; or the answer is put off to a later sweep), 1 for the
# usual worktree_missing ping. Anything unknown or failing ends in 1.
# Needs ROOT BOT STATUS TS. The loop that calls this reads markers.tsv on stdin: children get none.
settle_missing() {
  local KEY common= sha= branch= tip def
  KEY="$(state_key "$ROOT")"
  # Already pinged: the usual dedupe keeps it quiet, and there is nothing left to decide.
  ! "$JQ" -e --arg status "$STATUS" '.status == $status' "$STATE/$KEY.json" >/dev/null 2>&1 || return 1
  # Checked within the hour and still here (the ping could not be sent): do not ask again.
  [ -z "$(find "$STATE/$KEY.wm-checked" -mmin -60 -print 2>/dev/null)" ] || return 1
  # Finished, but a turn was still running there: wait for it without asking again.
  [ ! -f "$STATE/$KEY.wm-deferred" ] || ! turn_running "$KEY" || return 0
  rm -f "$STATE/$KEY.wm-deferred"
  # The sweep holds the shared lock: at most 5 entries per run and none started after 30 seconds. The
  # rest stay quiet until a later sweep.
  [ -n "$WM_DEADLINE" ] || WM_DEADLINE=$(($(date +%s) + 30))
  [ "$WM_CHECKS" -lt 5 ] && [ "$(date +%s)" -lt "$WM_DEADLINE" ] || return 0
  WM_CHECKS=$((WM_CHECKS + 1))
  if type registry_thread_closed >/dev/null 2>&1 && registry_thread_closed "$ROOT" </dev/null; then
    drop_worktree 'thread settled, archived or deleted'; return
  fi
  [ ! -f "$STATE/$KEY.git" ] || { IFS= read -r common; IFS= read -r sha; IFS= read -r branch; } < "$STATE/$KEY.git"
  if [ -n "$branch" ] && [ -d "$common" ]; then
    def="$(git --git-dir="$common" symbolic-ref -q --short refs/remotes/origin/HEAD 2>/dev/null)"
    def="${def#origin/}"
    case "$branch" in
      main|master|"$def") ;;   # the default branch says nothing about this thread's work
      *)
        tip="$(git --git-dir="$common" rev-parse -q --verify "refs/heads/$branch^{commit}" 2>/dev/null)" || tip="$sha"
        local reason=
        if branch_merged "$common" "$tip" "${def:-main}" "$sha"; then
          reason="branch $branch merged"
        else
          ! pr_finished "$common" "$branch" "$tip" "$sha" || reason="PR for $branch merged or closed"
        fi
        if [ -n "$reason" ]; then
          # A turn that is still running reports its own end; decide after it, or after a day.
          if turn_running "$KEY"; then touch "$STATE/$KEY.wm-deferred"; return 0; fi
          drop_worktree "$reason"; return
        fi ;;
    esac
  fi
  mkdir -p "$STATE" 2>/dev/null && touch "$STATE/$KEY.wm-checked"
  return 1
}

# A live harness is conservative evidence of an active turn, including tool/CI
# waits. Match executable names in argv, not arbitrary mentions of "codex".
# lsof is restricted to candidate PIDs and cwd, so no recursive file scan.
# Returns 0 when one runs in the worktree, 1 when none does, 2 when it cannot tell.
harness_running() {
  local pids result cwd root
  root="$(cd "$1" 2>/dev/null && pwd -P)" || return 2
  pids="$(pgrep -f '(^|/|[[:space:]])(codex|claude|claude-code|agent-harness|agy)([[:space:]]|$)' 2>/dev/null)"
  result=$?
  [ "$result" -eq 1 ] && return 1
  [ "$result" -eq 0 ] || return 2
  pids="$(printf '%s' "$pids" | paste -sd, -)"
  cwd="$(lsof -a -p "$pids" -d cwd -Fn 2>/dev/null)" || return 2
  while IFS= read -r line; do
    case "$line" in
      "n$root"|"n$root/"*) return 0 ;;
    esac
  done <<< "$cwd"
  return 1
}

process() {
ROOT="$1"
HARNESS="$2"
LAST="$3"
SESSION="${4:-}"
TRANSCRIPT="${5:-}"
SESSION_CWD="${6:-}"
TS="$(date '+%Y-%m-%dT%H:%M:%S%z')"
NOW="$(date +%s)"
route_reset
NO_STALL_MARK=
STATUS_FILE="$(status_file "$ROOT")"
if has_marker "$ROOT"; then
  BOT="$(marker_bot "$ROOT")"
  ROUTE=marker
  ensure_marker "$ROOT" "$BOT"
  remember_git "$ROOT"
  # Sentinel preserves trailing newlines for byte-exact dedupe of the payload.
  STATUS="$( { [ -f "$STATUS_FILE" ] && head -c 2000 "$STATUS_FILE" || printf turn_ended_no_status; }; printf '.')"
  STATUS="${STATUS%.}"
else
  # No marker. If we have seen this worktree before, the marker was removed with the
  # worktree, or the session is still running in an old path. Tell the bot anyway.
  BOT="$(awk -F'\t' -v r="$ROOT" '$1==r {b=$2} END{print b}' "$MAP" 2>/dev/null | tr -cd 'a-z0-9_-')"
  if [ -z "$BOT" ]; then
    # Always logged (no debug flag needed), so a missed callback is visible.
    echo "$TS $HARNESS no-marker $ROOT" >> "$LOG"
    return 0
  fi
  ROUTE=map
  STATUS="worktree_missing worktree $ROOT no longer has a marker (deleted or moved); read the thread for its real state"
  # Per-bot opt-out: GROKBOT_SKIP_WORKTREE_MISSING=1 in <bot>.env drops these pings (a cleanup that removes
  # many worktrees otherwise wakes the bot once per worktree). Logged once per worktree.
  if grep -qx 'GROKBOT_SKIP_WORKTREE_MISSING=1' "$DIR/$BOT.env" 2>/dev/null; then
    _wmk="$STATE/$(printf '%s' "$ROOT" | shasum -a 256 | awk '{print $1}').wm-skipped"
    [ -f "$_wmk" ] || { echo "$TS $BOT worktree_missing skipped $ROOT" >> "$LOG"; touch "$_wmk"; }
    return 0
  fi
  # A removal on purpose (thread closed, branch merged, PR merged or closed) is not reported by the sweep.
  # Turn ends still are: they carry the thread's last message.
  if [ "$HARNESS" = sweep ] && [ ! -e "$ROOT" ] && settle_missing; then return 0; fi
fi

KEY="$(printf '%s' "$ROOT" | shasum -a 256 | awk '{print $1}')"
CACHE="$STATE/$KEY.json"
WORD="$(printf '%s' "$STATUS" | awk 'NR==1 {print $1}')"
# Registry first, so it is current even when this turn is not sent (waiting, duplicate). Sweeps
# only update rows they already know; the thread id of other worktrees never comes from our env.
if [ "$HARNESS" = sweep ]; then
  registry_record sweep
else
  EVENT_US="${GROKBOT_HOOK_US:-}"
  registry_record turn
  registry_resolve "$ROOT" "$REG_ENV_THREAD"
fi
SAVED_TRANSCRIPT="$("$JQ" -r '.transcript // empty' "$CACHE" 2>/dev/null)"
# Keep the newest transcript path even when this Stop is not sent (dedupe, waiting): the stall
# check uses it, and a new session in the same worktree must replace the old one's path.
if [ -n "$TRANSCRIPT" ] && [ "$TRANSCRIPT" != "$SAVED_TRANSCRIPT" ] && [ -f "$CACHE" ]; then
  "$JQ" --arg t "$TRANSCRIPT" '. + {transcript:$t}' "$CACHE" > "$CACHE.tmp" 2>/dev/null && mv -f "$CACHE.tmp" "$CACHE"
  SAVED_TRANSCRIPT="$TRANSCRIPT"
fi
CLOCK="$("$JQ" -r '.clock // empty' "$CACHE" 2>/dev/null)"
case "$CLOCK" in *[!0-9]*|'') CLOCK="$NOW"; NOCLOCK=1 ;; *) NOCLOCK= ;; esac
# Track file changes separately from delivery state. Include high-resolution mtime
# and inode so rewriting the same line also starts a new stall period.
REVISION="$(perl -MTime::HiRes=stat -e '
  my @s = stat($ARGV[0]); print @s ? join(":", @s[1,7,9]) : "missing";
' "$STATUS_FILE")"
OBSERVED="$STATE/$KEY.observed"
if ! "$JQ" -e --arg revision "$REVISION" --arg status "$STATUS"   '.revision == $revision and .status == $status' "$OBSERVED" >/dev/null 2>&1; then
  "$JQ" -n --arg revision "$REVISION" --arg status "$STATUS"     '{revision:$revision,status:$status}' > "$OBSERVED.tmp" &&
    mv -f "$OBSERVED.tmp" "$OBSERVED"
  rm -f "$STATE/$KEY.stalled" "$STATE/$KEY.waiting"
fi
# Dead turn: the turn-start hook recorded a turn that never reported its end (no Stop), and no
# harness is left in the worktree. This beats the status word below, so a follow-up turn on a
# `done` or `waiting` thread that died is reported too. With a harness still running the usual
# rules below apply (approval? ping, waiting reminder, done is skipped).
TURN_DEAD=
if [ "$HARNESS" = sweep ] && has_marker "$ROOT" && turn_open "$KEY"; then
  # Once per dead turn, however the status file changes afterwards.
  [ "$(cat "$STATE/$KEY.turndead" 2>/dev/null)" != "$TURN_START" ] || return 0
  # Quiet since the later of the turn start and the last status write.
  LIVE="$(perl -e 'my $m = (stat($ARGV[0]))[9] || 0; print $m > $ARGV[1] ? $m : $ARGV[1]' "$STATUS_FILE" "$((TURN_START / 1000000))")"
  AGE=$((NOW - LIVE))
  [ "$AGE" -ge "$((STALL_MINUTES * 60))" ] || return 0
  harness_running "$ROOT"
  case $? in
    1) TURN_DEAD=1
       [ -f "$STATUS_FILE" ] || STATUS=no_status
       STATUS="stalled $((AGE / 60))m turn_died $STATUS"
       WORD=stalled ;;
    2) return 0 ;;  # pgrep or lsof failed: prefer a missed alert to a false one
  esac
fi
if [ -n "$TURN_DEAD" ]; then
  : # STATUS is final
elif [ "$WORD" = waiting ]; then
  [ ! -f "$STATE/$KEY.waiting" ] || { record_only; return 0; }
  if [ ! -f "$CACHE" ]; then
    "$JQ" -n --argjson clock "$NOW" '{clock:$clock}' > "$CACHE"
  elif [ -n "$NOCLOCK" ]; then
    # A stall marker may have created the cache without a clock; start the waiting clock now.
    "$JQ" --argjson clock "$NOW" '. + {clock:$clock}' "$CACHE" > "$CACHE.tmp" && mv -f "$CACHE.tmp" "$CACHE"
  fi
  if [ "$((NOW - CLOCK))" -lt "$STALE" ]; then
    echo "$TS $HARNESS skip=waiting $ROOT" >> "$LOG"
    record_only
    return 0
  fi
  STATUS="stale $STATUS"
elif [ "$HARNESS" = sweep ] && has_marker "$ROOT"; then
  [ "$WORD" != "done" ] || return 0
  if [ -f "$STATE/$KEY.stalled" ]; then
    # Already pinged for this status revision. New activity from a running harness ends that
    # stall, so a later one (another prompt, same status text) pings again.
    if harness_running "$ROOT" && recently_active "$ROOT"; then rm -f "$STATE/$KEY.stalled"; fi
    return 0
  fi
  MODIFIED="$(perl -e 'print((stat($ARGV[0]))[9] || (stat($ARGV[1]))[9] || time)'     "$STATUS_FILE" "$(marker_file "$ROOT")")"
  # No previous ping means the file timestamp alone determines age.
  if [ ! -f "$CACHE" ]; then CLOCK="$MODIFIED"; fi
  [ "$MODIFIED" -le "$CLOCK" ] || CLOCK="$MODIFIED"
  AGE=$((NOW - CLOCK))
  [ "$AGE" -ge "$((STALL_MINUTES * 60))" ] || return 0
  harness_running "$ROOT"
  case $? in
    0)
      # A harness is alive, so this may be a turn blocked on an approval prompt that no hook
      # reported. Finished or already actionable statuses are an idle open session, not a stall.
      case "$WORD" in failed|needs_input|idle) return 0 ;; esac
      # Long builds and quiet turns: any recent file, git, or session-log activity means working.
      ! recently_active "$ROOT" || return 0
      # AGE is measured from the status file or last ping, so it can overstate the quiet time;
      # every activity probe was quiet for at least GROKBOT_STALL_MINUTES, so report that.
      STATUS="stalled ${STALL_MINUTES}m approval? $STATUS" ;;
    1) STATUS="stalled $((AGE / 60))m $STATUS" ;;
    *) return 0 ;;  # pgrep or lsof failed: prefer a missed alert to a false one
  esac
elif [ "$WORD" != needs_input ] && [ "$WORD" != failed ] &&
  "$JQ" -e --arg status "$STATUS" '.status == $status' "$CACHE" >/dev/null 2>&1; then
  echo "$TS $HARNESS skip=duplicate $ROOT" >> "$LOG"
  record_only
  return 0
fi

BRANCH="$(git -C "$ROOT" branch --show-current 2>/dev/null)"
echo "$TS $HARNESS bot=$BOT branch=$BRANCH status=$(printf '%s' "$STATUS" | head -n1 | head -c 80)" >> "$LOG"
post
RC=$?
[ -z "$TURN_DEAD" ] || [ "$RC" -eq 2 ] || registry_mark_stalled "${STATUS#stalled * }"
if [ "$RC" -eq 0 ]; then
  # Delivery records for sweep_runs, written only after a successful post: the exact turn end (µs) that a
  # turn-end ping reported, and the start of a dead turn whose turn_died ping went out. turn_ended and
  # turndead are written before the post, so they cannot say whether the bot was told.
  # Each holds "<µs> <thread id>": several threads can share a project's root checkout, so a record only
  # covers its own thread there.
  # A copy per thread ($STATE/threads/<sha256 of the thread id>.*) keeps a sibling's later ping in the
  # same checkout from replacing it.
  _ds=
  if [ -n "$TURN_DEAD" ]; then
    _ds=dead_sent; write_epoch "$STATE/$KEY.dead_sent" "$TURN_START ${THREAD_ID:-}"
  elif [ "$HARNESS" != sweep ] && [ -n "${EVENT_US:-}" ]; then
    _ds=end_sent; write_epoch "$STATE/$KEY.end_sent" "$EVENT_US ${THREAD_ID:-}"
  fi
  if [ -n "$_ds" ] && [ -n "${THREAD_ID:-}" ] && mkdir -p "$STATE/threads" 2>/dev/null; then
    write_epoch "$STATE/threads/$(state_key "$THREAD_ID").$_ds" "$([ "$_ds" = dead_sent ] && echo "$TURN_START" || echo "$EVENT_US") $THREAD_ID"
  fi
  [ "$WORD" != waiting ] || touch "$STATE/$KEY.waiting"
  "$JQ" -n --arg status "$STATUS" --arg transcript "${TRANSCRIPT:-$SAVED_TRANSCRIPT}" --argjson clock "$(date +%s)" \
    '{status:$status,clock:$clock,transcript:$transcript}' > "$CACHE.tmp" && mv -f "$CACHE.tmp" "$CACHE"
fi
}

# Succeeds when there is any sign of life newer than GROKBOT_STALL_MINUTES in a worktree.
recently_active() {
  local path="$1" gitdir slug d
  # Files in the worktree, ignoring .git and node_modules. Build outputs count as activity.
  [ -n "$(find "$path" \( -name .git -o -name node_modules \) -prune -o -type f -mmin "-$STALL_MINUTES" -print -quit 2>/dev/null)" ] && return 0
  # Git metadata: commits, staging and checkouts touch these and nothing in the tree.
  gitdir="$(git -C "$path" rev-parse --absolute-git-dir 2>/dev/null)"
  if [ -n "$gitdir" ] && [ -n "$(find "$gitdir/index" "$gitdir/HEAD" "$gitdir/logs/HEAD" -mmin "-$STALL_MINUTES" -print -quit 2>/dev/null)" ]; then
    return 0
  fi
  # Session transcript: the path saved by the last Stop ping, and Claude's per-directory
  # project logs. These keep changing during a long agent turn even with no file edits.
  slug="$(printf '%s' "$path" | sed 's/[^A-Za-z0-9]/-/g')"
  # Also the dirs named by GROKBOT_CLAUDE_DIRS / GROKBOT_EXTRA_CLAUDE_DIRS / CLAUDE_CONFIG_DIR.
  local extra=() p dirs=()
  IFS=: read -r -a extra <<< "${GROKBOT_CLAUDE_DIRS:-}:${GROKBOT_EXTRA_CLAUDE_DIRS:-}:${CLAUDE_CONFIG_DIR:-}"
  dirs=("$HOME/.claude/projects/$slug" "$HOME"/.claude-*/projects/"$slug")
  for p in ${extra[@]+"${extra[@]}"}; do
    [ -z "$p" ] || dirs+=("${p%/}/projects/$slug")
  done
  for d in "${dirs[@]}"; do
    [ -d "$d" ] || continue
    [ -n "$(find "$d" -maxdepth 1 -name '*.jsonl' -mmin "-$STALL_MINUTES" -print -quit 2>/dev/null)" ] && return 0
  done
  local saved key
  key="$(printf '%s' "$path" | shasum -a 256 | awk '{print $1}')"
  # The transcript the turn-start hook saw (a first turn has no Stop ping yet), then the last Stop's.
  saved="$(head -n1 "$STATE/$key.transcript" 2>/dev/null)"
  if [ -n "$saved" ] && [ -f "$saved" ] && [ -n "$(find "$saved" -mmin "-$STALL_MINUTES" -print -quit 2>/dev/null)" ]; then
    return 0
  fi
  saved="$("$JQ" -r '.transcript // empty' "$STATE/$key.json" 2>/dev/null)"
  if [ -n "$saved" ] && [ -f "$saved" ] && [ -n "$(find "$saved" -mmin "-$STALL_MINUTES" -print -quit 2>/dev/null)" ]; then
    return 0
  fi
  return 1
}

# Turn start (claude-start, codex-start). Runs under the sweep lock: marker map, thread registry.
# Needs START_US, the time the hook fired in microseconds. Sends nothing.
start_turn() {
  ROOT="$1"
  HARNESS="$2"
  SESSION="${3:-}"
  LAST=
  TS="$(date '+%Y-%m-%dT%H:%M:%S%z')"
  has_marker "$ROOT" || return 0
  BOT="$(marker_bot "$ROOT")"
  [ -n "$BOT" ] || return 0
  ensure_marker "$ROOT" "$BOT"
  remember_git "$ROOT"
  STATUS=running
  WORD=running
  EVENT_US="${START_US:-}"
  registry_record start
  registry_resolve "$ROOT" "${4:-}"
}

# Turn starts seen before the worktree had a marker (a thread writes it with its first
# command, after its first prompt). $STATE/pending/<key> holds: worktree, microseconds, thread id, harness,
# session id, transcript path. Once the marker exists the start is adopted as if the hook had seen it; if the turn
# has already ended meanwhile (Stop writes turn_ended) it is just dropped. Unclaimed ones expire.
adopt_pending() {
  local f root epoch tid harness session transcript key end cur NOW_P
  NOW_P="$(date +%s)"
  [ -d "$STATE/pending" ] || return 0
  for f in "$STATE"/pending/*; do
    [ -f "$f" ] || continue
    { IFS= read -r root; IFS= read -r epoch; IFS= read -r tid; IFS= read -r harness; IFS= read -r session; IFS= read -r transcript; } < "$f" || true
    case "$epoch" in *[!0-9]*|'') rm -f "$f"; continue ;; esac
    if [ -n "$root" ] && has_marker "$root"; then
      key="$(state_key "$root")"
      end="$(cat "$STATE/$key.turn_ended" 2>/dev/null)"
      case "$end" in *[!0-9]*|'') end=0 ;; esac
      cur="$(cat "$STATE/$key.turn_started" 2>/dev/null)"
      case "$cur" in *[!0-9]*|'') cur=0 ;; esac
      # Only a start newer than everything recorded: a later prompt may have run meanwhile.
      if [ "$end" -lt "$epoch" ] && [ "$cur" -lt "$epoch" ]; then
        write_epoch "$STATE/$key.turn_started" "$epoch"
        [ -z "$transcript" ] || printf '%s\n' "$transcript" > "$STATE/$key.transcript"
        # A subshell: start_turn sets globals (HARNESS, ROOT, BOT, ...) the caller still needs.
        ( START_US="$epoch"; start_turn "$root" "${harness:-claude-start}" "$session" "$tid" )
      fi
      rm -f "$f"
    elif [ ! -d "$root" ] || [ "$((NOW_P - epoch / 1000000))" -gt 86400 ]; then
      rm -f "$f"
    fi
  done
}

sweep() {
  # Check all known worktrees; process preserves missing-marker delivery.
  while IFS=$'\t' read -r path bot; do
    [ -n "$path" ] && [ -n "$bot" ] || continue
    [ "$path" = "$CURRENT" ] && continue
    process "$path" sweep ""
  done < "$MAP"
}

# sweep_approvals: T3 knows every request that is waiting for a human (an approval prompt or a
# question). Any such request older than GROKBOT_APPROVAL_MINUTES (default 3) gets one ping per
# request, so a prompt that no hook reported (hook not registered, marker missing, harness not
# running the hook) is still noticed. The bot comes from the thread's own marker, else its parent
# thread's, else the project's (registry_route). Sent as `stalled <N>m approval_pending <kind>`.
# Failed sends are retried by later sweeps, three attempts at most. At most 5 sends per run.
sweep_approvals() {
  local rows rid tid kind created f key n=0 age tries rc offset=0 page pages=0
  [ "$APPROVAL_MINUTES" -gt 0 ] || return 0
  mkdir -p "$STATE/approvals" 2>/dev/null || return 0
  # T3 keeps a handled request pending until its human acts, so the oldest ones come back every time:
  # read the list a page at a time (up to 10 pages) instead of only its head.
  while [ "$pages" -lt 10 ]; do
    rows="$(registry_pending_requests "$((APPROVAL_MINUTES * 60))" 172800 "$offset")" || return 0
    [ -n "$rows" ] || break
    page="$(printf '%s\n' "$rows" | wc -l | tr -d ' ')"
    offset=$((offset + page)); pages=$((pages + 1))
    while IFS="$REG_US" read -r rid tid kind created; do
      [ -n "$rid" ] && [ -n "$tid" ] || continue
      case "$created" in *[!0-9]*|'') continue ;; esac
      key="$(state_key "$rid")"
      f="$STATE/approvals/$key"
      [ ! -f "$f" ] || continue          # once per request: sent, no route or no webhook
      tries="$(cat "$f.tries" 2>/dev/null)"
      case "$tries" in *[!0-9]*|'') tries=0 ;; esac
      [ "$tries" -lt 3 ] || continue
      # Sends and failed lookups both count: a dead T3 must not keep the sweep lock for minutes.
      [ "$n" -lt 5 ] || { REG_SNAP_ROOT=; return 0; }
      TS="$(date '+%Y-%m-%dT%H:%M:%S%z')"
      HARNESS=sweep
      route_reset
      registry_route "" "$tid"; rc=$?
      if [ "$rc" -ne 0 ]; then
        if [ "$rc" -eq 1 ]; then
          echo "$TS sweep no-route approval thread=$tid kind=$kind" >> "$LOG"
          printf 'noroute\n' > "$f"
        else
          # The lookup failed (T3 busy, thread or ancestor not found): try again on later sweeps.
          echo "$TS sweep route-lookup-failed approval thread=$tid kind=$kind" >> "$LOG"
          printf '%s\n' "$((tries + 1))" > "$f.tries"
          n=$((n + 1))
        fi
        continue
      fi
      n=$((n + 1))
      age=$(( ($(date +%s) - created) / 60 ))
      BOT="$ROUTE_BOT"; ROOT="$SUB_ROOT"
      STATUS="stalled ${age}m approval_pending $kind"
      LAST=; SESSION=; TRANSCRIPT=; SESSION_CWD=
      BRANCH="$(git -C "$ROOT" branch --show-current 2>/dev/null)"
      THREAD_ID="$SUB_ID"; THREAD_TITLE="$SUB_TITLE"; PROJECT_ID=; THREAD_SOURCE=t3db
      REG_SNAP_ROOT="$ROOT"
      # Only a thread in another bot's worktree names itself separately from the bot's own threads.
      case "$ROUTE" in marker|map) SUB_ID=; SUB_TITLE= ;; esac
      NO_STALL_MARK=1                    # not a worktree stall: leave the status-based stall state alone
      echo "$TS sweep route=$ROUTE bot=$BOT branch=$BRANCH status=$STATUS thread=$THREAD_ID" >> "$LOG"
      post; rc=$?
      NO_STALL_MARK=
      case "$rc" in
        0|2) printf '%s\n' "$([ "$rc" = 0 ] && echo sent || echo nowebhook)" > "$f" ;;
        *) printf '%s\n' "$((tries + 1))" > "$f.tries" ;;
      esac
    done <<< "$rows"
    [ "$page" -ge 200 ] || break
  done
  REG_SNAP_ROOT=
}

# run_bot <worktree> <thread id>: sets BOT and ROUTE for a failed run, first match wins: the worktree's
# marker, markers.tsv, the registry's row for the thread, then the thread's launch brief in T3 (a thread
# that failed before it ran its first command has no marker yet, but its brief names the bot). Never the
# parent or project routes: too imprecise for "this run failed". Returns 0 (BOT set), 1 (nobody) or 2
# (the T3 lookup failed: try again later). Sets RUN_LOOKUP=1 when it had to ask T3.
# <shared>=1 (a thread in the project's root checkout, which other threads share): the thread's own
# registry row and brief come first, the checkout's marker and markers.tsv entry only after them.
run_bot() {
  local wt="$1" tid="$2" shared="${3:-}" rc
  BOT=; ROUTE=; RUN_LOOKUP=
  if [ "$shared" = 1 ]; then
    BOT="$(registry_thread_bot "$tid" 2>/dev/null | tr -cd 'a-z0-9_-')"; ROUTE=registry
    [ -z "$BOT" ] || return 0
    RUN_LOOKUP=1
    BOT="$(registry_thread_brief_bot "$tid" </dev/null)"; rc=$?
    ROUTE=brief
    [ "$rc" -ne 0 ] || [ -z "$BOT" ] || return 0
    BOT=; ROUTE=
    [ "$rc" -ne 2 ] || return 2
    shared=0
    run_bot "$wt" "$tid" 0; rc=$?
    RUN_LOOKUP=1
    return "$rc"
  fi
  if [ -n "$wt" ] && [ -d "$wt" ] && has_marker "$wt"; then
    BOT="$(marker_bot "$wt")"; ROUTE=marker
  fi
  if [ -z "$BOT" ] && [ -n "$wt" ]; then
    BOT="$(awk -F'\t' -v r="$wt" '$1==r {b=$2} END{print b}' "$MAP" 2>/dev/null | tr -cd 'a-z0-9_-')"; ROUTE=map
  fi
  if [ -z "$BOT" ]; then
    BOT="$(registry_thread_bot "$tid" 2>/dev/null | tr -cd 'a-z0-9_-')"; ROUTE=registry
  fi
  if [ -z "$BOT" ]; then
    RUN_LOOKUP=1
    BOT="$(registry_thread_brief_bot "$tid" </dev/null)"; rc=$?
    ROUTE=brief
    [ "$rc" -eq 0 ] && [ -n "$BOT" ] && return 0
    BOT=; ROUTE=
    return "$rc"
  fi
}

# run_window <µs>: the time lies within the current run (between $started and $completed, both µs).
run_window() {
  case "$1" in *[!0-9]*|'') return 1 ;; esac
  [ -n "$started" ] && [ -n "$completed" ] && [ "$1" -ge "$started" ] && [ "$1" -le "$completed" ]
}

# sweep_runs: T3 marks a run failed when its provider never answers (for example the session did not
# open: not signed in, quota). No harness ran, so no hook fired and the bot would wait forever. Every
# failed run of the last 48 hours in an open thread gets one `failed` ping to the thread's bot, so it
# can relaunch on another model. Sent as `failed open_failed <provider>: <message>`, or `run_failed`
# when the provider session had started (the message comes from T3's error item for the run).
# Once per run id in $STATE/runs; a failed send is retried by later sweeps, three attempts at most; at
# most 5 sends or T3 lookups per run. The first sweep only records what already failed (baseline), so
# installing this never replays old failures. A started run is `covered` (nothing sent) only when the bot
# already heard about its turn: a Stop hook ended a turn after the run began (turn_ended) AND that Stop was
# delivered (the dedupe cache's clock, written only after a successful post, is not older than it), or the
# dead-turn sweep reported a turn that started inside the run (turndead). All times are compared in
# microseconds. The ping is not a turn end: the status file and the dedupe cache stay as they are.
# GROKBOT_RUN_FAILURES=0 turns this off.
sweep_runs() {
  local rows rid tid prov started completed signal wt title project msg
  local f key n=0 tries rc offset=0 page pages=0 dir baseline= listed=0 kind wk end td eth tth cd cth
  [ "${GROKBOT_RUN_FAILURES:-1}" != 0 ] || return 0
  mkdir -p "$STATE" 2>/dev/null || return 0
  dir="$STATE/runs"
  if [ ! -d "$dir" ]; then
    baseline=1; dir="$STATE/runs.baseline.$$"
    rm -rf "$dir"; mkdir -p "$dir" 2>/dev/null || return 0
  fi
  while [ "$pages" -lt 10 ]; do
    rows="$(registry_failed_runs 172800 "$offset")" || { [ -z "$baseline" ] || rm -rf "$dir"; return 0; }
    [ -n "$rows" ] || break
    page="$(printf '%s\n' "$rows" | wc -l | tr -d ' ')"
    offset=$((offset + page)); pages=$((pages + 1))
    while IFS="$REG_US" read -r rid tid prov started completed signal wt title project shared msg; do
      [ -n "$rid" ] && [ -n "$tid" ] || continue
      key="$(state_key "$rid")"
      f="$dir/$key"
      if [ -n "$baseline" ]; then printf 'baseline\n' > "$f"; listed=$((listed + 1)); continue; fi
      [ ! -f "$f" ] || continue          # once per run: sent, covered, no route or no webhook
      tries="$(cat "$f.tries" 2>/dev/null)"
      case "$tries" in *[!0-9]*|'') tries=0 ;; esac
      [ "$tries" -lt 3 ] || continue
      TS="$(date '+%Y-%m-%dT%H:%M:%S%z')"
      case "$started" in *[!0-9]*) started= ;; esac    # microseconds since the epoch
      case "$completed" in *[!0-9]*) completed= ;; esac
      kind=run_failed
      if [ -z "$started" ] || [ "$signal" = 1 ]; then kind=open_failed; fi
      if [ "$kind" = run_failed ] && [ -n "$wt" ]; then
        wk="$(state_key "$wt")"
        # The turn ran. Two things mean the bot was already told: a delivered turn-end ping for a turn that
        # ended after the run began (end_sent), or a delivered turn_died ping for a turn that began inside
        # the run (dead_sent). Both are written by process() only after a successful post, in microseconds.
        # In a shared root checkout a record covers only the thread it names.
        end=; eth=; td=; tth=; cd=; cth=
        if [ "$shared" = 1 ]; then
          # The thread's own records: the checkout's hold only the latest thread that pinged.
          read -r end eth < "$STATE/threads/$(state_key "$tid").end_sent" 2>/dev/null || true
          read -r td tth < "$STATE/threads/$(state_key "$tid").dead_sent" 2>/dev/null || true
          [ "$eth" = "$tid" ] || end=
          [ "$tth" = "$tid" ] || td=
          # And, checked on its own: a turn_died ping from the stall sweep often knows no thread and writes
          # only the checkout's record. A thread-less one counts when its turn began while this run was live,
          # the same rule that marks the checkout's open turn as this run's below.
          read -r cd cth < "$STATE/$wk.dead_sent" 2>/dev/null || true
          [ -z "$cth" ] || cd=
        else
          read -r end eth < "$STATE/$wk.end_sent" 2>/dev/null || true
          read -r td tth < "$STATE/$wk.dead_sent" 2>/dev/null || true
        fi
        case "$end" in *[!0-9]*|'') end=-1 ;; esac
        if [ "$end" -ge "$started" ] || run_window "$td" || run_window "$cd"; then
          echo "$TS sweep run covered thread=$tid run=$rid" >> "$LOG"
          printf 'covered\n' > "$f"
          continue
        fi
      fi
      # Sends and T3 lookups both count: a dead T3 must not keep the sweep lock for minutes.
      [ "$n" -lt 5 ] || { REG_SNAP_ROOT=; return 0; }
      HARNESS=t3-run
      route_reset
      run_bot "$wt" "$tid" "$shared"; rc=$?
      [ -z "$RUN_LOOKUP" ] || n=$((n + 1))
      if [ "$rc" -ne 0 ]; then
        if [ "$rc" -eq 1 ]; then
          echo "$TS sweep no-route run thread=$tid run=$rid" >> "$LOG"
          printf 'noroute\n' > "$f"
        else
          echo "$TS sweep route-lookup-failed run thread=$tid run=$rid" >> "$LOG"
          printf '%s\n' "$((tries + 1))" > "$f.tries"
        fi
        continue
      fi
      if [ ! -f "$DIR/$BOT.env" ]; then
        echo "$TS sweep run no-webhook bot=$BOT thread=$tid run=$rid" >> "$LOG"
        printf 'nowebhook\n' > "$f"
        continue
      fi
      [ -n "$RUN_LOOKUP" ] || n=$((n + 1))
      prov="$(printf '%s' "$prov" | tr -cd 'A-Za-z0-9._:-' | head -c 60)"
      msg="$(printf '%s' "$msg" | tr '\000-\037' ' ' | head -c 200)"
      STATUS="failed $kind ${prov:-unknown}: ${msg:-(no details)}"
      ROOT="$wt"
      LAST=; SESSION=; TRANSCRIPT=; SESSION_CWD=
      BRANCH=; [ -z "$ROOT" ] || BRANCH="$(git -C "$ROOT" branch --show-current 2>/dev/null)"
      THREAD_ID="$tid"; THREAD_SOURCE=t3db
      reg_clean "$title" 200 field; THREAD_TITLE="$REG_C"
      reg_clean "$project" 200; PROJECT_ID="$REG_C"
      REG_SNAP_ROOT="$ROOT"              # the payload names this thread, whatever the registry row says
      NO_STALL_MARK=1
      echo "$TS sweep run route=$ROUTE bot=$BOT branch=$BRANCH status=$(printf '%s' "$STATUS" | head -c 80) thread=$THREAD_ID run=$rid" >> "$LOG"
      post; rc=$?
      NO_STALL_MARK=
      case "$rc" in
        0|2)
          printf '%s\n' "$([ "$rc" = 0 ] && echo sent || echo nowebhook)" > "$f"
          # The bot knows the open turn is over: the dead-turn sweep must not report it a second time. Only a
          # turn that began before the run ended is meant: a later one is a replacement turn that may die on
          # its own and keeps its own alert.
          # In a shared root checkout the open turn may belong to another thread: only a turn that began
          # while this run was live (between its start and its end) is taken as this run's own.
          if [ "$rc" = 0 ] && [ -n "$completed" ] && [ -n "$ROOT" ] && has_marker "$ROOT"; then
            wk="$(state_key "$ROOT")"
            if turn_open "$wk" && [ "$TURN_START" -le "$completed" ] &&
               { [ "$shared" != 1 ] || { [ -n "$started" ] && [ "$TURN_START" -ge "$started" ]; }; }; then
              write_epoch "$STATE/$wk.turndead" "$TURN_START"
            fi
          fi ;;
        *) printf '%s\n' "$((tries + 1))" > "$f.tries" ;;
      esac
    done <<< "$rows"
    [ "$page" -ge 200 ] || break
  done
  REG_SNAP_ROOT=
  # Per-thread delivery records only matter within the 48 hour window.
  [ ! -d "$STATE/threads" ] || find "$STATE/threads" -type f -mtime +3 -delete 2>/dev/null
  if [ -n "$baseline" ]; then
    if mv "$dir" "$STATE/runs" 2>/dev/null; then
      echo "$(date '+%Y-%m-%dT%H:%M:%S%z') sweep runs baseline n=$listed" >> "$LOG"
    else
      rm -rf "$dir"
    fi
  fi
}

# sweep_agy_hooks: T3 gives every Antigravity profile its own hooks.json and never links the user's, so a
# new profile has no hook until install.sh runs again. Log it once per profile.
sweep_agy_hooks() {
  local d key
  for d in "${T3CODE_HOME:-$HOME/.t3}"/userdata/providers/antigravity/*/; do
    [ -d "$d" ] || continue
    d="${d%/}"
    ! grep -qsF 'notify.sh antigravity' "$d/config/hooks.json" || continue
    key="$(state_key "$d")"
    [ ! -f "$STATE/agy-hooks-missing/$key" ] || continue
    mkdir -p "$STATE/agy-hooks-missing" 2>/dev/null && : > "$STATE/agy-hooks-missing/$key"
    echo "$(date '+%Y-%m-%dT%H:%M:%S%z') antigravity-hooks-missing $d" >> "$LOG"
  done
}

# sweep_broken_hooks: log once per (hook file, broken script path) when a configured bridge
# hook points at a missing or non-executable notify.sh. Clear the marker once repaired.
sweep_broken_hooks() {
  local broken file path key active=$'\n' f b
  broken="$(check_broken_hooks)"
  if [ -n "$broken" ]; then
    mkdir -p "$STATE/hooks-broken" 2>/dev/null || return 0
    while IFS=$'\t' read -r file path; do
      [ -n "$file" ] && [ -n "$path" ] || continue
      key="$(state_key "$file|$path")"
      active="$active$key"$'\n'
      if [ ! -f "$STATE/hooks-broken/$key" ]; then
        : > "$STATE/hooks-broken/$key"
        echo "$(date '+%Y-%m-%dT%H:%M:%S%z') hooks-broken $file $path" >> "$LOG"
      fi
    done <<< "$broken"
  fi
  if [ -d "$STATE/hooks-broken" ]; then
    for f in "$STATE/hooks-broken"/*; do
      [ -f "$f" ] || continue
      b="${f##*/}"
      case "$active" in
        *$'\n'"$b"$'\n'*) ;;
        *) rm -f "$f" ;;
      esac
    done
  fi
}

worker() {
  local mode="$HARNESS"   # process() overwrites HARNESS, so remember whether this is the launchd sweep
  case "$mode" in
    claude-start|codex-start|antigravity-start)
      # Bookkeeping only: no sweep, no registry upkeep, so a prompt never waits on more than this.
      START_US="${GROKBOT_HOOK_US:-}"
      start_turn "$CURRENT" "$mode" "$SESSION_ID" "$REG_ENV_THREAD"
      echo "$(date '+%Y-%m-%dT%H:%M:%S%z') worker-complete" >> "$LOG"
      return 0 ;;
  esac
  adopt_pending
  [ -z "$CURRENT" ] || process "$CURRENT" "$HARNESS" "$MESSAGE" "$SESSION_ID" "$TRANSCRIPT_PATH" "$CWD"
  # Before the stall sweep: a run-failure ping marks the worktree's open turn as reported (turndead), so
  # the sweep below does not also send turn_died for it in this same run.
  sweep_runs
  [ ! -f "$MAP" ] || sweep
  sweep_approvals
  sweep_agy_hooks
  sweep_broken_hooks
  atoll_replay
  # Registry upkeep (look up missing thread ids, re-check old rows, prune). Small batches per hook,
  # bigger ones for the launchd sweep. Skipped when nothing was ever recorded.
  if [ -f "$REG_DB" ] || [ -f "$MAP" ]; then
    if [ "$mode" = --sweep ]; then registry_refresh full; else registry_refresh; fi
  fi
  echo "$(date '+%Y-%m-%dT%H:%M:%S%z') worker-complete" >> "$LOG"
}

# Private entry point used only with an inherited locked file descriptor.
if [ "$HARNESS" = --worker ]; then
  HARNESS="$2"
  CURRENT="$3"
  MESSAGE="$4"
  SESSION_ID="${5:-}"
  TRANSCRIPT_PATH="${6:-}"
  CWD="${7:-}"
  worker
  exit 0
fi

locked_worker() {
  mkdir -p "$STATE" || return 0
  # Perl ships with macOS and shasum. Kernel flock releases on process exit;
  # no PID files or stale-lock deletion are needed. Keep the lock file in place.
  perl -MFcntl=:flock -e '
    $^F = 255; # Preserve the lock descriptor across exec into the worker.
    open my $lock, ">>", shift @ARGV or exit 0;
    flock($lock, LOCK_EX) or exit 0;
    exec @ARGV;
    exit 0;
  ' "$STATE/lock" /bin/bash "$0" --worker "$HARNESS" "$CURRENT" "$MESSAGE" "$SESSION_ID" "$TRANSCRIPT_PATH" "$CWD"
}

# Approval prompts: claude-notify (Claude Code Notification). Always ping, never dedupe, never write
# the status file or the dedupe cache. Runs without the sweep lock so the ping is not queued behind a
# sweep. codex-permission (Codex PermissionRequest) never gets here: it only logs, at the top.
approval_summary() {
  # Sets SUMMARY (one line, 200 bytes at most) and MESSAGE. Returns 1 for notifications that
  # are not about approval or input, which are ignored.
  local type detail
  case "$HARNESS" in
    claude-notify)
      type="$(printf '%s' "$INPUT" | "$JQ" -r '.notification_type | strings' 2>/dev/null)"
      MESSAGE="$(printf '%s' "$INPUT" | "$JQ" -r '.message | strings' 2>/dev/null | head -c 1500)"
      case "$type" in
        permission_prompt|elicitation_dialog|elicitation_url_dialog|agent_needs_input) ;;
        '') # Older versions send no type: only the permission message is about approval.
          case "$MESSAGE" in *[Pp]ermission*) ;; *) return 1 ;; esac ;;
        *) return 1 ;;  # idle_prompt (turn-end pings cover it), auth_success, quota_*, ...
      esac
      # Best effort: the notification text names the tool, the transcript has the command.
      if [ -n "$TRANSCRIPT_PATH" ] && [ -f "$TRANSCRIPT_PATH" ]; then
        detail="$(tail -n 15 "$TRANSCRIPT_PATH" 2>/dev/null | "$JQ" -rR 'fromjson? | select(.type=="assistant")
          | .message.content[]? | select(.type=="tool_use")
          | "\(.name): \(.input.command // .input.description // .input.file_path // .input.url // "")"' 2>/dev/null | tail -n 1)"
      fi
      SUMMARY="${detail:-$MESSAGE}"
      ;;
    *) return 1 ;;
  esac
  SUMMARY="$(printf '%s' "$SUMMARY" | tr '\n\r\t' '   ' | head -c 200)"
  [ -n "$SUMMARY" ] || SUMMARY="(no details)"
}

approval() {
  local d top root bot routed=
  approval_summary || exit 0
  d="$(cd "$CWD" 2>/dev/null && pwd -P || echo "$CWD")"
  top="$(git -C "$d" rev-parse --show-toplevel 2>/dev/null || echo "$d")"
  root=
  route_reset
  NO_STALL_MARK=
  while :; do
    has_marker "$d" && { root="$d"; break; }
    [ "$d" = "$top" ] || [ "$d" = / ] || [ "$d" = . ] && break
    d="$(dirname "$d")"
  done
  TS="$(date '+%Y-%m-%dT%H:%M:%S%z')"
  if [ -n "$root" ]; then
    bot="$(marker_bot "$root")"
    ROUTE=marker
  else
    # Marker removed with the worktree: fall back to the marker map, as Stop does.
    root="$top"
    bot="$(awk -F'\t' -v r="$root" '$1==r {b=$2} END{print b}' "$MAP" 2>/dev/null | tr -cd 'a-z0-9_-')"
    [ -z "$bot" ] || ROUTE=map
  fi
  if [ -z "$bot" ]; then
    # No marker at all. A sub-thread that a bot's thread delegated never got one: ask T3 who its
    # parent is and use that thread's bot (or the project's bot for an agent-launched thread).
    if registry_route "$root" "$REG_ENV_THREAD"; then
      bot="$ROUTE_BOT"; routed=1
      echo "$TS $HARNESS route=$ROUTE bot=$bot sub=${SUB_ID:-none} parent=${PARENT_ID:-none} $root" >> "$LOG"
    else
      echo "$TS $HARNESS no-marker $top" >> "$LOG"
      exit 0
    fi
  fi
  BOT="$bot"
  ROOT="$root"
  SESSION="$SESSION_ID"
  TRANSCRIPT="$TRANSCRIPT_PATH"
  SESSION_CWD="$CWD"
  LAST="$MESSAGE"
  BRANCH="$(git -C "$ROOT" branch --show-current 2>/dev/null)"
  if [ -n "$routed" ]; then
    # Not this bot's worktree: no registry row for it. The payload names the sub-thread instead.
    THREAD_ID="$SUB_ID"; THREAD_TITLE="$SUB_TITLE"; PROJECT_ID=; THREAD_SOURCE=t3db
    REG_SNAP_ROOT="$ROOT"
  else
    # Registry: keep the thread row current, using the status file as it is (this ping does not
    # change it). A first event for a worktree may be an approval prompt, so this can create the row.
    STATUS_FILE="$(status_file "$ROOT")"
    STATUS="$( { [ -f "$STATUS_FILE" ] && head -c 2000 "$STATUS_FILE" || printf turn_ended_no_status; }; printf '.')"
    STATUS="${STATUS%.}"
    WORD="$(printf '%s' "$STATUS" | awk 'NR==1 {print $1}')"
    registry_record approval
    registry_resolve "$ROOT" "$REG_ENV_THREAD"
  fi
  STATUS="needs_input approval $SUMMARY"
  echo "$TS $HARNESS bot=$BOT branch=$BRANCH status=$(printf '%s' "$STATUS" | head -c 80)" >> "$LOG"
  ( post </dev/null >/dev/null 2>&1; echo "$(date '+%Y-%m-%dT%H:%M:%S%z') worker-complete" >> "$LOG" ) &
  wait
}

# Turn-start and turn-end hooks, synchronous part: two tiny file writes with the time the hook fired,
# so the order of start and end never depends on how long the (locked, backgrounded) worker waits.
# hook_turn_start returns 1 when the worker has nothing to do.
hook_turn_start() {
  local key
  mkdir -p "$STATE" 2>/dev/null || return 1
  key="$(state_key "$CURRENT")"
  if has_marker "$CURRENT"; then
    hook_us
    write_epoch "$STATE/$key.turn_started" "$GROKBOT_HOOK_US" || return 1
    [ -z "$TRANSCRIPT_PATH" ] || printf '%s\n' "$TRANSCRIPT_PATH" > "$STATE/$key.transcript"
    rm -f "$STATE/pending/$key"
    return 0
  fi
  # No marker yet. A thread writes .t3-callback with its first command, after its first prompt, so
  # remember the start for T3 worktrees only; the next sweep adopts it once the marker exists.
  is_t3_worktree "$CURRENT" || return 1
  mkdir -p "$STATE/pending" 2>/dev/null || return 1
  hook_us
  printf '%s\n%s\n%s\n%s\n%s\n%s\n' "$CURRENT" "$GROKBOT_HOOK_US" "$REG_ENV_THREAD" "$HARNESS" "$SESSION_ID" "$TRANSCRIPT_PATH" \
    > "$STATE/$key.pending.$$" && mv -f "$STATE/$key.pending.$$" "$STATE/pending/$key"
  return 1
}

hook_turn_end() {
  local key
  has_marker "$CURRENT" || [ -d "$STATE/pending" ] || return 0
  mkdir -p "$STATE" 2>/dev/null || return 0
  key="$(state_key "$CURRENT")"
  ! has_marker "$CURRENT" || { hook_us; write_epoch "$STATE/$key.turn_ended" "$GROKBOT_HOOK_US"; }
  rm -f "$STATE/pending/$key"
}

# antigravity_message: the text for last_message of an Antigravity Stop. The transcript is JSONL; the
# last PLANNER_RESPONSE with text is the agent's final answer. Only the tail is read (a long session's
# transcript is large, and a cut first line is just skipped). When the turn did not end normally the
# reason and error follow as one more line, kept inside the 1500 bytes.
antigravity_message() {
  local text= reason err note= keep=1500
  if [ -n "$TRANSCRIPT_PATH" ] && [ -f "$TRANSCRIPT_PATH" ]; then
    text="$(tail -c 4000000 "$TRANSCRIPT_PATH" 2>/dev/null | tail -n 200 | "$JQ" -rRs '
      split("\n") | map(fromjson? | select(type == "object" and .type == "PLANNER_RESPONSE"
        and (.content | type == "string") and (.content | length > 0)) | .content) | last // empty' 2>/dev/null)"
  fi
  reason="$(printf '%s' "$INPUT" | "$JQ" -r '.terminationReason | strings' 2>/dev/null | tr -cd 'A-Za-z0-9_' | head -c 60)"
  case "$reason" in
    ''|NO_TOOL_CALL|TERMINAL_STEP_TYPE) ;;
    *)
      err="$(printf '%s' "$INPUT" | "$JQ" -j '.error | strings' 2>/dev/null | tr '\000-\037' ' ' | head -c 200)"
      note="[antigravity stop: $reason${err:+: $err}]"
      keep=$((1500 - $(printf '%s' "$note" | wc -c) - 1)) ;;
  esac
  if [ -z "$note" ]; then
    printf '%s' "$text" | head -c 1500
  else
    { [ -z "$text" ] || { printf '%s' "$text" | head -c "$keep"; printf '\n'; }; printf '%s' "$note"; } | head -c 1500
  fi
}

CURRENT=
SESSION_ID=
TRANSCRIPT_PATH=
CWD=
MESSAGE=
if [ "$HARNESS" != --sweep ]; then
  [ -n "$INPUT_READ" ] || INPUT="$(cat 2>/dev/null)"
  case "$HARNESS" in
    antigravity|antigravity-start)
      # camelCase fields; cwd first, then the first workspace path.
      CWD="$(printf '%s' "$INPUT" | "$JQ" -r '[.cwd, .workspacePaths[0]?] | map(strings | select(length > 0)) | .[0] // empty' 2>/dev/null)"
      SESSION_ID="$(printf '%s' "$INPUT" | "$JQ" -r '.conversationId | strings' 2>/dev/null)"
      TRANSCRIPT_PATH="$(printf '%s' "$INPUT" | "$JQ" -r '.transcriptPath | strings' 2>/dev/null)" ;;
    *)
      CWD="$(printf '%s' "$INPUT" | "$JQ" -r '.cwd // empty' 2>/dev/null)"
      SESSION_ID="$(printf '%s' "$INPUT" | "$JQ" -r '.session_id | strings' 2>/dev/null)"
      TRANSCRIPT_PATH="$(printf '%s' "$INPUT" | "$JQ" -r '.transcript_path | strings' 2>/dev/null)" ;;
  esac
  [ -n "$CWD" ] || CWD="$PWD"
  case "$HARNESS" in
    claude-notify)
      # Background everything, including the filtering, so the harness never waits on us.
      ( approval </dev/null >/dev/null 2>&1 & ) >/dev/null 2>&1
      exit 0 ;;
  esac
  CURRENT="$(git -C "$CWD" rev-parse --show-toplevel 2>/dev/null || echo "$CWD")"
  case "$HARNESS" in
    antigravity) MESSAGE="$(antigravity_message)" ;;
    *) MESSAGE="$(printf '%s' "$INPUT" | "$JQ" -r '.last_assistant_message // empty' 2>/dev/null | head -c 1500)" ;;
  esac
  case "$HARNESS" in
    claude-start|codex-start|antigravity-start) hook_turn_start || exit 0 ;;
    *) hook_turn_end ;;
  esac
fi
if [ "$HARNESS" = --sweep ]; then
  # launchd must retain a live main process until its sweep finishes.
  locked_worker </dev/null >/dev/null 2>&1
else
  # Network and opportunistic sweep work never hold up the harness.
  ( locked_worker </dev/null >/dev/null 2>&1 & ) >/dev/null 2>&1
fi
exit 0
