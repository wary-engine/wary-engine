#!/usr/bin/env sh
set -eu
REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$REPO_ROOT"
PY=".venv/bin/python"
[ -x "$PY" ] || PY="python3"
exec "$PY" -m wary.librarian.reconcile_pipeline "$@"
