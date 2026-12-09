#!/usr/bin/env bash
# A few live requests that check every assumption the run depends on.
# Writes _state/PREFLIGHT_OK only if every check passes. Read the sample lines it prints.
set -uo pipefail
cd "$(dirname "$0")"
PY=python3; [[ -x .venv/bin/python ]] && PY=.venv/bin/python
if tmux has-session -t geni 2>/dev/null; then echo "a run is active (tmux session 'geni'); ./stop.sh first"; exit 1; fi
"$PY" geni.py preflight "$@"
code=$?
echo "preflight exit $code at $(date -Is)" >> _state/logs/exits.log
exit $code
