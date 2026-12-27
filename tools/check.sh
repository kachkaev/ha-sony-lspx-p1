#!/usr/bin/env bash
# The checks to run on a change: ruff, mypy and the tests. CI (.github/workflows/tests.yml) runs this script too, and
# besides it the tests on the minimum Home Assistant, hassfest and the Marketplace validation.
#
#   tools/check.sh                            # lint, then all tests with coverage
#   tools/check.sh lint                       # only ruff and mypy
#   tools/check.sh test                       # only the tests, with coverage (above 95% in every module)
#   tools/check.sh test tests/test_clock.py   # only these tests (any pytest arguments), without coverage
#   PYTEST_ADDOPTS="-n auto" tools/check.sh   # pytest options for a run with coverage
#
# Uses .venv in this checkout, else the python on PATH. A git worktree has no .venv of its own: set PYTHON to the main
# checkout's .venv/bin/python there.
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ -z "${PYTHON:-}" ]]; then
  if [[ -x .venv/bin/python ]]; then PYTHON=.venv/bin/python; else PYTHON=python; fi
fi

"$PYTHON" -c "import pytest" 2>/dev/null || {
  echo "$PYTHON has no pytest: set PYTHON to the python of the environment made as in the README (Development)" >&2
  exit 1
}

# CI uses the versions pinned in requirements_test.txt; an environment made before they were raised has others.
warn_unless_pinned() {
  local pinned installed
  pinned=$(sed -n "s/^$1==//p" requirements_test.txt)
  installed=$("$PYTHON" -m "$1" --version | awk '{print $2}')
  if [[ "$installed" != "$pinned" ]]; then
    echo "warning: $1 $installed here, $pinned in requirements_test.txt" >&2
  fi
}

lint() {
  warn_unless_pinned ruff
  warn_unless_pinned mypy
  "$PYTHON" -m ruff check .
  "$PYTHON" -m ruff format --check .
  "$PYTHON" -m mypy
}

run_tests() {
  if [[ $# -gt 0 ]]; then
    "$PYTHON" -m pytest -q "$@"
  else
    "$PYTHON" -m pytest -q --cov
    "$PYTHON" tools/check_coverage.py
  fi
}

case "${*:-all}" in
  all)
    lint
    run_tests
    ;;
  lint) lint ;;
  test | "test "*)
    shift
    run_tests "$@"
    ;;
  *)
    echo "usage: tools/check.sh [lint | test [pytest arguments]]" >&2
    exit 2
    ;;
esac
