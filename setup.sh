#!/usr/bin/env bash
# One-time setup on the machine that will run the scrape. Idempotent. No sudo, no system changes.
# The engine needs only Python >= 3.10 (standard library). A venv is made only if requirements.txt lists extras.
set -euo pipefail
cd "$(dirname "$0")"
command -v tmux >/dev/null || { echo "tmux missing (needed by run.sh): install tmux via your package manager (e.g. apt/dnf/brew install tmux)"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || { echo "python3 >= 3.10 needed (have $(python3 -V))"; exit 1; }
if [[ -s requirements.txt ]] && grep -qv '^\s*#' requirements.txt; then
  if command -v uv >/dev/null; then
    [[ -d .venv ]] || uv venv -q .venv
    VIRTUAL_ENV=.venv uv pip install -q -r requirements.txt
  else
    [[ -d .venv ]] || python3 -m venv .venv
    .venv/bin/pip install -q -r requirements.txt
  fi
  echo "python extras installed into .venv"
fi
chmod +x ./*.sh ./*.py
mkdir -p _state/logs
PY=python3; [[ -x .venv/bin/python ]] && PY=.venv/bin/python
"$PY" -c 'import core; print("engine core", core.CORE_VERSION)'
echo "free space here: $(df -h --output=avail . | tail -1 | tr -d ' ')"
echo "setup done. Next: python3 geni.py auth --pkce --client-id YOUR_APP_KEY --client-secret YOUR_APP_SECRET (then ./preflight.sh)"
