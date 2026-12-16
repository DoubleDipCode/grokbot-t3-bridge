#!/bin/bash
# Shared by install.sh, uninstall.sh and notify.sh. Meant to be sourced, not run.
#
# grokbot_load_config <file>
#   Reads the optional local config file (default ~/.grokbot-hooks/config). It is NOT sourced:
#   each line is parsed as KEY=value and only the keys in GROKBOT_CONFIG_KEYS are accepted, so
#   the file cannot run code. Blank lines and # comments are ignored. Values may be wrapped in
#   single or double quotes (text after the closing quote, such as a # comment, is ignored; an unterminated quote skips the line); nothing inside is expanded, except a leading ~ or $HOME in the
#   directory keys. A real environment variable (non-empty) always wins over the file.
#
# grokbot_resolve_claude_dirs
#   Fills the array CLAUDE_DIRS with the Claude config dirs to touch and CLAUDE_DIRS_MISSING
#   with explicitly named dirs that do not exist. See the function for the rules.
#
# grokbot_resolve_antigravity_dirs
#   Fills the array ANTIGRAVITY_DIRS with the Antigravity "gemini dirs" (the parents of config/hooks.json)
#   and ANTIGRAVITY_DIRS_MISSING with explicitly named ones that do not exist.
#
# grokbot_assert_under_root <path>
#   When GROKBOT_ALLOWED_ROOT is set and non-empty, resolves both GROKBOT_ALLOWED_ROOT and <path>
#   to physical paths (without GNU realpath -m) and exits 1 with a message on stderr if <path>
#   escapes GROKBOT_ALLOWED_ROOT. No-op when GROKBOT_ALLOWED_ROOT is unset or empty.

GROKBOT_CONFIG_KEYS="GROKBOT_CLAUDE_DIRS GROKBOT_EXTRA_CLAUDE_DIRS GROKBOT_ANTIGRAVITY_DIRS GROKBOT_EXTRA_ANTIGRAVITY_DIRS GROKBOT_RUN_FAILURES GROKBOT_STALL_MINUTES GROKBOT_STALE_SECONDS GROKBOT_STATE_DIR GROKBOT_REGISTRY GROKBOT_SUMMARY_MAX GROKBOT_T3_CLI GROKBOT_T3_DB GROKBOT_T3_DB_LOOKUP GROKBOT_ROUTE_PARENT GROKBOT_ROUTE_PROJECT GROKBOT_APPROVAL_MINUTES GROKBOT_ATOLL_URL GROKBOT_ATOLL_ORG GROKBOT_ATOLL_LIVE_BOTS GROKBOT_ATOLL_SHADOW_BOTS GROKBOT_ATOLL_KEY_FILE"

# Expand a leading ~ or $HOME in each colon-separated entry. Prints the rewritten list.
grokbot__expand_home() {
  local list="$1" part out="" sep="" parts
  IFS=: read -r -a parts <<< "$list"
  # Keep a trailing empty list safe on bash 3.2 (empty array under set -u).
  # shellcheck disable=SC2016,SC2088 # the patterns are literal text, not expansions
  for part in ${parts[@]+"${parts[@]}"}; do
    case "$part" in
      '~'|'~/'*) part="$HOME${part#\~}" ;;
      '$HOME'|'$HOME/'*) part="$HOME${part#\$HOME}" ;;
      '${HOME}'|'${HOME}/'*) part="$HOME${part#\$\{HOME\}}" ;;
    esac
    out="$out$sep$part"
    sep=":"
  done
  printf '%s' "$out"
}

grokbot_load_config() {
  local file="$1" line key value q rest
  [ -f "$file" ] && [ -r "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"          # leading whitespace
    case "$line" in ''|'#'*) continue ;; esac
    case "$line" in 'export '*) line="${line#export }"; line="${line#"${line%%[![:space:]]*}"}" ;; esac
    case "$line" in *=*) ;; *) continue ;; esac
    key="${line%%=*}"
    key="${key%"${key##*[![:space:]]}"}"             # trailing whitespace
    case " $GROKBOT_CONFIG_KEYS " in *" $key "*) ;; *) continue ;; esac
    [ -z "${!key:-}" ] || continue                   # environment wins
    value="${line#*=}"
    value="${value#"${value%%[![:space:]]*}"}"
    case "$value" in
      \"*|\'*)
        # Quoted: take what is between the opening quote and the next matching quote; anything
        # after it (spaces, a # comment) is dropped.
        q="${value:0:1}"
        rest="${value:1}"
        case "$rest" in *"$q"*) value="${rest%%"$q"*}" ;; *) continue ;; esac
        ;;
      *)
        value="${value%%[[:space:]]#*}"              # trailing " # comment"
        value="${value%"${value##*[![:space:]]}"}"
        ;;
    esac
    case "$key" in
      GROKBOT_CLAUDE_DIRS|GROKBOT_EXTRA_CLAUDE_DIRS|GROKBOT_ANTIGRAVITY_DIRS|GROKBOT_EXTRA_ANTIGRAVITY_DIRS|GROKBOT_STATE_DIR|GROKBOT_ATOLL_KEY_FILE) value="$(grokbot__expand_home "$value")" ;;
    esac
    [ -n "$value" ] || continue
    printf -v "$key" '%s' "$value"
  done < "$file"
  return 0
}

# Which Claude Code config dirs to touch, existing ones only, each once (by physical path):
#   GROKBOT_CLAUDE_DIRS set (env or config): exactly those dirs, colon separated, like PATH.
#   otherwise: ~/.claude, $CLAUDE_CONFIG_DIR, and every ~/.claude-* directory that holds a
#   settings.json. Those auto-detected entries must be real directories (a symlinked
#   ~/.claude-foo is skipped, it would only repeat another dir) and backup-looking names
#   (*.bak*, *.backup*, *.old, *.orig) are skipped.
# GROKBOT_EXTRA_CLAUDE_DIRS (colon separated) is added to the auto-detected list only; an explicit
# GROKBOT_CLAUDE_DIRS is a full override and ignores it.
# Dirs named explicitly (any of the above except the ~/.claude-* scan) are used when they exist,
# even without a settings.json; missing ones are listed in CLAUDE_DIRS_MISSING.
grokbot_resolve_claude_dirs() {
  CLAUDE_DIRS=()
  CLAUDE_DIRS_MISSING=()
  local seen=$'\n' dir real parts p base

  grokbot__add_dir() {   # explicit entry: must exist
    dir="${1%/}"
    [ -n "$dir" ] || return 0
    if [ ! -d "$dir" ]; then
      CLAUDE_DIRS_MISSING+=("$dir")
      return 0
    fi
    real="$(cd -P -- "$dir" 2>/dev/null && pwd -P)" || return 0
    case "$seen" in *$'\n'"$real"$'\n'*) return 0 ;; esac
    seen="$seen$real"$'\n'
    CLAUDE_DIRS+=("$dir")
  }

  if [ -n "${GROKBOT_CLAUDE_DIRS:-}" ]; then
    IFS=: read -r -a parts <<< "$GROKBOT_CLAUDE_DIRS"
    for p in ${parts[@]+"${parts[@]}"}; do grokbot__add_dir "$p"; done
  else
    # ~/.claude and CLAUDE_CONFIG_DIR are the usual defaults: only when they exist, silently.
    [ ! -d "$HOME/.claude" ] || grokbot__add_dir "$HOME/.claude"
    [ -z "${CLAUDE_CONFIG_DIR:-}" ] || grokbot__add_dir "$CLAUDE_CONFIG_DIR"
    for dir in "$HOME"/.claude-*; do
      [ -d "$dir" ] && [ ! -L "$dir" ] && [ -f "$dir/settings.json" ] || continue
      base="${dir##*/}"
      case "$base" in *.bak*|*.backup*|*.old|*.orig|*~) continue ;; esac
      grokbot__add_dir "$dir"
    done
    if [ -n "${GROKBOT_EXTRA_CLAUDE_DIRS:-}" ]; then
      IFS=: read -r -a parts <<< "$GROKBOT_EXTRA_CLAUDE_DIRS"
      for p in ${parts[@]+"${parts[@]}"}; do grokbot__add_dir "$p"; done
    fi
  fi
  unset -f grokbot__add_dir
  return 0
}

# Which Antigravity (agy) gemini dirs to touch, existing ones only, each once (by physical path). The hooks
# live in <dir>/config/hooks.json. A plain agy uses ~/.gemini; T3 Code runs agy with its own profile dir per
# Antigravity provider instance, ${T3CODE_HOME:-~/.t3}/userdata/providers/antigravity/<hash>/, and links
# nothing from ~/.gemini into it, so each profile needs its own hooks.json.
#   GROKBOT_ANTIGRAVITY_DIRS set (env or config): exactly those dirs, colon separated.
#   otherwise: ~/.gemini and every T3 profile dir, plus GROKBOT_EXTRA_ANTIGRAVITY_DIRS (colon separated).
# Missing explicitly named dirs are listed in ANTIGRAVITY_DIRS_MISSING. Nothing is created here.
grokbot_resolve_antigravity_dirs() {
  ANTIGRAVITY_DIRS=()
  ANTIGRAVITY_DIRS_MISSING=()
  local seen=$'\n' d r parts p

  grokbot__add_agy_dir() {   # $1: dir; $2: "explicit" when a missing dir should be reported
    d="${1%/}"
    [ -n "$d" ] || return 0
    if [ ! -d "$d" ]; then
      [ "${2:-}" != explicit ] || ANTIGRAVITY_DIRS_MISSING+=("$d")
      return 0
    fi
    r="$(cd -P -- "$d" 2>/dev/null && pwd -P)" || return 0
    case "$seen" in *$'\n'"$r"$'\n'*) return 0 ;; esac
    seen="$seen$r"$'\n'
    ANTIGRAVITY_DIRS+=("$d")
  }

  if [ -n "${GROKBOT_ANTIGRAVITY_DIRS:-}" ]; then
    IFS=: read -r -a parts <<< "$GROKBOT_ANTIGRAVITY_DIRS"
    for p in ${parts[@]+"${parts[@]}"}; do grokbot__add_agy_dir "$p" explicit; done
  else
    grokbot__add_agy_dir "$HOME/.gemini"
    for d in "${T3CODE_HOME:-$HOME/.t3}"/userdata/providers/antigravity/*/; do
      grokbot__add_agy_dir "$d"
    done
    if [ -n "${GROKBOT_EXTRA_ANTIGRAVITY_DIRS:-}" ]; then
      IFS=: read -r -a parts <<< "$GROKBOT_EXTRA_ANTIGRAVITY_DIRS"
      for p in ${parts[@]+"${parts[@]}"}; do grokbot__add_agy_dir "$p" explicit; done
    fi
  fi
  unset -f grokbot__add_agy_dir
  return 0
}

grokbot_assert_under_root() {
  local allowed="${GROKBOT_ALLOWED_ROOT:-}" target="${1:-}" root cur suffix base resolved_cur resolved part
  local -a parts=()
  [ -n "$allowed" ] || return 0
  case "$allowed" in
    *$'\n'*)
      echo "error: GROKBOT_ALLOWED_ROOT contains a newline" >&2
      exit 1
      ;;
  esac
  case "$target" in
    *$'\n'*)
      echo "error: refusing path containing a newline" >&2
      exit 1
      ;;
  esac
  root="$(cd -P -- "$allowed" 2>/dev/null && pwd -P && printf x)" || {
    echo "error: GROKBOT_ALLOWED_ROOT does not exist or is not a directory: $allowed" >&2
    exit 1
  }
  root="${root%$'\nx'}"
  case "$root" in
    *$'\n'*)
      echo "error: resolved GROKBOT_ALLOWED_ROOT contains a newline" >&2
      exit 1
      ;;
  esac
  [ -n "$target" ] || {
    echo "error: empty path is outside GROKBOT_ALLOWED_ROOT ($root)" >&2
    exit 1
  }
  case "$target" in
    /*) cur="$target" ;;
    *) cur="$PWD/$target" ;;
  esac
  while [ "$cur" != / ] && [ "${cur%/}" != "$cur" ]; do
    cur="${cur%/}"
  done
  suffix=""
  while [ ! -e "$cur" ] && [ ! -L "$cur" ]; do
    [ "$cur" != / ] || break
    base="${cur##*/}"
    suffix="/$base$suffix"
    if [ "$cur" = "/$base" ]; then
      cur="/"
    else
      cur="${cur%/*}"
    fi
  done
  if [ -d "$cur" ]; then
    resolved_cur="$(cd -P -- "$cur" 2>/dev/null && pwd -P && printf x)" || {
      echo "error: cannot resolve directory $cur" >&2
      exit 1
    }
    resolved_cur="${resolved_cur%$'\nx'}"
  elif [ -L "$cur" ] || [ -e "$cur" ]; then
    resolved_cur=""
    if [ -e "$cur" ]; then
      resolved_cur="$(perl -MCwd=abs_path -e 'my $p = abs_path($ARGV[0]); print "$p\nx" if defined $p' "$cur" 2>/dev/null || true)"
      resolved_cur="${resolved_cur%$'\nx'}"
    fi
    if [ -z "$resolved_cur" ]; then
      echo "error: cannot safely resolve path $target (broken symlink or inaccessible: $cur)" >&2
      exit 1
    fi
  else
    echo "error: cannot resolve path $target" >&2
    exit 1
  fi
  case "$resolved_cur" in
    *$'\n'*)
      echo "error: refusing resolved path containing a newline: $target" >&2
      exit 1
      ;;
  esac
  [ "$resolved_cur" != / ] || resolved_cur=""
  resolved=""
  IFS=/ read -r -a parts <<< "$resolved_cur$suffix"
  for part in ${parts[@]+"${parts[@]}"}; do
    case "$part" in
      ''|'.') continue ;;
      '..') resolved="${resolved%/*}" ;;
      *) resolved="$resolved/$part" ;;
    esac
  done
  [ -n "$resolved" ] || resolved="/"
  if [ "$root" != / ]; then
    case "$resolved" in
      "$root"|"$root"/*) ;;
      *)
        echo "error: refusing path outside GROKBOT_ALLOWED_ROOT ($root): $target (resolved: $resolved)" >&2
        exit 1
        ;;
    esac
  fi
  return 0
}
