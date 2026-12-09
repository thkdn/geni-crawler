#!/usr/bin/env bash
# Runs inside the tmux session started by run.sh. Not meant to be called directly.
cd "$(dirname "$0")"
PY=$1; MODE=$2; shift 2
INHIBIT=("$@"); ARGS=()
for i in "${!INHIBIT[@]}"; do [[ ${INHIBIT[$i]} == -- ]] && { ARGS=("${INHIBIT[@]:i+1}"); INHIBIT=("${INHIBIT[@]:0:i}"); break; }; done
"${INHIBIT[@]}" "$PY" geni.py "$MODE" "${ARGS[@]}" 2>&1 | tee -a _state/logs/console.log
echo "$MODE exit ${PIPESTATUS[0]} at $(date -Is)" | tee -a _state/logs/exits.log
echo "(ended; this window stays open for reading. ./status.sh to review, tmux kill-session -t geni to close)"
exec sleep infinity
