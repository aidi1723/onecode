#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${PYTHON:-}"
if [[ -z "$PYTHON_BIN" && -n "${VIRTUAL_ENV:-}" && -x "$VIRTUAL_ENV/bin/python" ]]; then
  PYTHON_BIN="$VIRTUAL_ENV/bin/python"
elif [[ -z "$PYTHON_BIN" && -x ".venv/bin/python" ]]; then
  PYTHON_BIN=".venv/bin/python"
fi
PYTHON_BIN="${PYTHON_BIN:-python3}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_SRC="${REPO_ROOT}/src"

if [[ "${ONECODE_VERIFY_OFFLINE:-}" == "1" ]]; then
  export UV_OFFLINE=1 PIP_NO_INDEX=1
fi

echo "install"
if PYTHONPATH="${REPO_SRC}${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -c "import onecode, textual, ruff, mypy, coverage" >/dev/null 2>&1; then
  echo "install skipped: onecode and test tools already available"
elif [[ "${ONECODE_VERIFY_OFFLINE:-}" == "1" ]]; then
  echo "Offline verification requires onecode, textual, ruff, mypy and coverage in $PYTHON_BIN" >&2
  exit 1
else
  if ! "$PYTHON_BIN" -m pip install -e ".[tui,dev]"; then
    "$PYTHON_BIN" -m venv "$REPO_ROOT/.venv"
    PYTHON_BIN="$REPO_ROOT/.venv/bin/python"
    "$PYTHON_BIN" -m pip install -e ".[tui,dev]"
  fi
fi

echo "compileall"
PYTHONPATH="${REPO_SRC}${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -m compileall src tests

echo "source-quality"
PYTHONPATH="${REPO_SRC}${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" scripts/check_source_quality.py src

if command -v uv >/dev/null 2>&1; then
  echo "uv-lock-check"
  uv lock --check
fi

echo "ruff"
PYTHONPATH="${REPO_SRC}${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -m ruff check src tests scripts

echo "mypy"
PYTHONPATH="${REPO_SRC}${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -m mypy src/

if [[ "${1:-}" != "--skip-tests" ]]; then
  echo "unittest"
  PYTHONPATH="${REPO_SRC}${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -m coverage run -m unittest discover -s tests -v
  echo "coverage"
  PYTHONPATH="${REPO_SRC}${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -m coverage report --fail-under=75
fi

echo "doctor"
PYTHONPATH="${REPO_SRC}${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -m onecode doctor
