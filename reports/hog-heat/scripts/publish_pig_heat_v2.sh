#!/usr/bin/env bash
# The timer always uses the primary checkout. Never write exports into it.
set -euo pipefail
umask 077
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/../../.."
exec 9>"${PIG_HEAT_DATA_DIR:?}/db/.pig_publish.lock"
flock -n 9
if [[ "$(git branch --show-current)" != main || -n "$(git status --porcelain)" ]]; then
  echo "[pig-heat-v2] Refusing sync outside a clean main checkout." >&2
  exit 1
fi
# Pin the installed scripts/config for the whole run, including the HK wait.
# Fetch AFTER collection so a GitHub outage cannot cost the morning backup.
base="$(git rev-parse HEAD)"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
git archive "$base" reports/hog-heat/scripts reports/hog-heat/config | tar -x -C "$tmp"
unset PYTHONPATH PYTHONHOME
python3 -B "$tmp/reports/hog-heat/scripts/scheduled_refresh.py" "$base" "$@"
