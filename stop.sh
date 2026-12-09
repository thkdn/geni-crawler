#!/usr/bin/env bash
# Stop cleanly: the current request finishes; a download stops within ~64 KB and keeps its .part for resume.
cd "$(dirname "$0")"
touch STOP
echo "STOP requested."
for i in $(seq 90); do pgrep -f 'geni\.py [a-z]+' >/dev/null || break; sleep 2; done
if pgrep -f 'geni\.py [a-z]+' >/dev/null; then echo "still running (a back-off pause ends within a second of STOP; check ./status.sh)"
else tmux kill-session -t geni 2>/dev/null; rm -f STOP; echo "stopped. ./run.sh resumes."; fi
