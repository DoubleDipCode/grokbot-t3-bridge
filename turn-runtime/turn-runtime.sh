#!/bin/bash
# Install and control the turn runtime reporter (docs/turn-runtime.md). Linux with systemd only.
# Every command is safe to repeat. It never touches the hooks or ~/.grokbot-hooks/config.
set -euo pipefail
umask 077

NAME=grokbot-turn-runtime.service
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR="${GROKBOT_TURN_DIR:-$HOME/.grokbot-hooks/turn-runtime}"
UNIT="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$NAME"
export GROKBOT_TURN_DIR="$DIR"

die() { echo "error: $*" >&2; exit 1; }
installed() { [ -f "$UNIT" ] && [ -f "$DIR/turn_runtime.py" ]; }
sc() { systemctl --user "$@"; }

cmd_install() {
  command -v python3 >/dev/null 2>&1 || die "python3 is required but not on PATH"
  command -v systemctl >/dev/null 2>&1 || die "systemctl is required (Linux with systemd)"
  # These would end up inside a quoted string of the unit file.
  case "$DIR" in *[\"\\%\$]*|*$'\n'*) die "unsupported character in $DIR" ;; esac
  mkdir -p "$DIR" "$(dirname "$UNIT")"
  chmod 700 "$DIR"
  if ! [ "$SRC" -ef "$DIR" ]; then
    install -m 700 "$SRC/turn_runtime.py" "$SRC/turn-runtime.sh" "$DIR/"
    install -m 600 "$SRC/$NAME" "$SRC/config.example.json" "$DIR/"
  fi
  if [ ! -f "$DIR/config.json" ]; then
    install -m 600 "$DIR/config.example.json" "$DIR/config.json"
    echo "Created $DIR/config.json (dry-run: nothing is sent)"
  fi
  local template
  template="$(cat "$DIR/$NAME")"
  printf '%s\n' "${template//@DIR@/"$DIR"}" > "$UNIT"
  sc daemon-reload
  echo "Installed to $DIR. The service was not started; start it with: $DIR/turn-runtime.sh on"
}

cmd_on() {
  installed || die "not installed; run: $SRC/turn-runtime.sh install"
  sc enable "$NAME"
  # restart, not start: a repeated install takes effect, and open turns are kept on disk.
  sc restart "$NAME"
  python3 "$DIR/turn_runtime.py" --status
}

cmd_off() {
  if ! installed; then echo "Not installed: nothing to turn off."; return 0; fi
  sc disable --now "$NAME" || die "could not stop $NAME"
  # End each turn that has a start in Atoll. If Atoll is down the events wait for the next `on`.
  python3 "$DIR/turn_runtime.py" --close-open || echo "warning: open turns were not closed" >&2
  echo "Off."
}

cmd_status() {
  if ! installed; then echo "Not installed."; return 0; fi
  local active enabled
  active="$(sc is-active "$NAME" 2>/dev/null || true)"
  enabled="$(sc is-enabled "$NAME" 2>/dev/null || true)"
  echo "service:     ${active:-unknown} (${enabled:-unknown})"
  python3 "$DIR/turn_runtime.py" --status
}

cmd_log() {
  [ -f "$DIR/turn-runtime.log" ] || { echo "No log yet."; return 0; }
  [ "$#" -gt 0 ] || set -- -n 50
  tail "$@" "$DIR/turn-runtime.log"
}

cmd_uninstall() {
  local purge=0
  case "${1:-}" in '') ;; --purge) purge=1 ;; *) die "unknown option $1" ;; esac
  cmd_off
  if [ -f "$UNIT" ]; then
    rm -f "$UNIT"
    sc daemon-reload
  fi
  # Only files this program made: DIR can be set by hand, so the folder is never removed wholesale.
  rm -f "$DIR/turn_runtime.py" "$DIR/turn-runtime.sh" "$DIR/$NAME" "$DIR/config.example.json"
  rm -rf "$DIR/__pycache__"
  if [ "$purge" = 1 ]; then
    rm -f "$DIR/config.json" "$DIR"/state.sqlite* "$DIR"/turn-runtime.log* "$DIR/lock"
    rmdir "$DIR" 2>/dev/null || true
    echo "Removed, including config and state."
  else
    echo "Removed. Config and state stay in $DIR (uninstall --purge removes them)."
  fi
}

main() {
  local command="${1:-}"
  [ "$#" -eq 0 ] || shift
  case "$command" in
    install|on|off|status) [ "$#" -eq 0 ] || die "$command takes no arguments"; "cmd_$command" ;;
    log) cmd_log "$@" ;;
    uninstall) cmd_uninstall "$@" ;;
    *) echo "usage: turn-runtime.sh install|on|off|status|log [tail options]|uninstall [--purge]" >&2; exit 2 ;;
  esac
}

# One line, so that bash has read all of it before uninstall removes this file.
main "$@"; exit
