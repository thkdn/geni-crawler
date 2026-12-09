#!/usr/bin/env bash
# Start (or resume) in a detached tmux session 'geni'. Safe over SSH.
#   ./run.sh                    full run / resume
#   ./run.sh --limit 5          pilot: five items
#   ./run.sh --pick ID ...      pilot: chosen items (edge cases)
#   ./run.sh MODE [options]     another long-running mode of this package (see ./geni.py -h)
# Watch: ./status.sh    Stop: ./stop.sh
set -uo pipefail
cd "$(dirname "$0")"
PY=python3; [[ -x .venv/bin/python ]] && PY=.venv/bin/python
[[ -f _state/PREFLIGHT_OK ]] || { echo "run ./preflight.sh first"; exit 1; }
if tmux has-session -t geni 2>/dev/null; then
  echo "tmux session 'geni' exists: still running, or a finished run's window is open."
  echo "  ./status.sh to check; tmux kill-session -t geni to close a finished one"; exit 1
fi
MODE=run
[[ ${1:-} != "" && ${1:0:1} != "-" ]] && { MODE=$1; shift; }
case $MODE in preflight|status|verify|export) echo "use ./$MODE.sh or $PY geni.py $MODE"; exit 1;; esac
rm -f STOP

# Keep the machine awake only if that needs no password; NO_INHIBIT=1 skips the attempt.
INHIBIT=()
if [[ -z "${NO_INHIBIT:-}" ]]; then
  if systemd-inhibit --no-ask-password --what=sleep:idle --mode=block true 2>/dev/null; then
    INHIBIT=(systemd-inhibit --no-ask-password --who=geni --why=long-download --mode=block --what=sleep:idle)
  fi
fi

tmux new-session -d -s geni -x 200 -y 50 "$(printf '%q ' "$PWD/_session.sh" "$PY" "$MODE" "${INHIBIT[@]}" -- "$@")"
sleep 2
tail -n 3 _state/logs/fetch.log 2>/dev/null
echo "started '$MODE' in tmux session 'geni'. ./status.sh for progress, ./stop.sh to stop cleanly."
