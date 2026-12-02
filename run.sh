#!/usr/bin/env bash
# Quick start without building anything.
cd "$(dirname "${BASH_SOURCE[0]}")"
if [[ -x .venv/bin/python ]]; then
  exec .venv/bin/python -m nternal "$@"
fi
exec python3 -m nternal "$@"
