#!/usr/bin/env bash
# Supervisor for scripts/quick_tunnel_watchdog.py: keeps the local quick-tunnel watchdog alive.
#
#   setsid nohup scripts/quick_tunnel_watchdog.sh >/dev/null 2>&1 < /dev/null &
#
# Writes its own pid to <state-dir>/supervisor.pid and the python watchdog pid to
# <state-dir>/watchdog.pid. A flock on <state-dir>/supervisor.lock prevents duplicates.
# Extra arguments are passed through to the python watchdog (e.g. --dry-run).
set -u

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${TUNNEL_WATCHDOG_STATE_DIR:-/workspace/linuxdo-ai-feed-runtime/tunnel-watchdog}"
PYTHON="${TUNNEL_WATCHDOG_PYTHON:-python3}"
mkdir -p "$STATE_DIR"

exec 9>"$STATE_DIR/supervisor.lock"
if ! flock -n 9; then
  echo "quick_tunnel_watchdog supervisor already running" >&2
  exit 3
fi
echo $$ >"$STATE_DIR/supervisor.pid"

child=""
trap 'echo "$(TZ=Asia/Taipei date +%FT%T%:z) supervisor: stopping" >>"$STATE_DIR/supervisor.log"; [ -n "$child" ] && kill -TERM "$child" 2>/dev/null; wait "$child" 2>/dev/null; rm -f "$STATE_DIR/supervisor.pid" "$STATE_DIR/watchdog.pid"; exit 0' TERM INT

backoff=5
while true; do
  started=$(date +%s)
  "$PYTHON" "$HERE/quick_tunnel_watchdog.py" --state-dir "$STATE_DIR" "$@" 9>&- &
  child=$!
  echo "$child" >"$STATE_DIR/watchdog.pid"
  wait "$child"
  code=$?
  child=""
  echo "$(TZ=Asia/Taipei date +%FT%T%:z) supervisor: watchdog exited code=$code; restarting in ${backoff}s" >>"$STATE_DIR/supervisor.log"
  if [ "$code" -eq 3 ]; then
    exit 3  # another watchdog holds the lock
  fi
  sleep "$backoff"
  # back off if it keeps dying immediately, reset after a healthy run
  if [ $(( $(date +%s) - started )) -lt 60 ]; then
    backoff=$(( backoff * 2 > 300 ? 300 : backoff * 2 ))
  else
    backoff=5
  fi
done
