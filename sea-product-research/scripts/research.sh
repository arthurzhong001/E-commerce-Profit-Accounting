#!/usr/bin/env bash
set -euo pipefail
PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${PROJECT}${PYTHONPATH:+:$PYTHONPATH}"
PYTHON_BIN="${SEA_RESEARCH_PYTHON:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
  elif command -v python >/dev/null 2>&1; then
    PYTHON_BIN="python"
  else
    echo "Python 3.10+ is required. Set SEA_RESEARCH_PYTHON." >&2
    exit 1
  fi
fi
exec "$PYTHON_BIN" -B -X utf8 -m commerce_research "$@"
