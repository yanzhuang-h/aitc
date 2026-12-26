#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "${BASH_SOURCE[0]}")/.."
exec .venv/bin/python -I -B tools/daily_export.py "$@"
