#!/usr/bin/env bash
# Progress report; no network. Over SSH:  ssh HOST ~/geni/status.sh
cd "$(dirname "$0")"
PY=python3; [[ -x .venv/bin/python ]] && PY=.venv/bin/python
PID=$(pgrep -f 'geni\.py [a-z]+' | head -1)
if [[ -n $PID ]]; then echo "process: RUNNING (pid $PID: $(ps -o args= -p "$PID" | cut -c1-90))"
else echo "process: not running   last exit: $(tail -n1 _state/logs/exits.log 2>/dev/null || echo none)"; fi
[[ -f STOP ]] && echo "STOP file present: stopping after the current request"
"$PY" geni.py status
echo "--- last log lines"
tail -n 8 _state/logs/fetch.log 2>/dev/null
"$PY" -c 'import core; print(core.EXIT_LEGEND)'
