#!/usr/bin/env bash
# Scheduled sync + secret scan + commit/push for AlphaNotes pig-heat dashboard.
# Configure runtime environment variables externally (e.g. via systemd unit or cron).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
JSON_REL="reports/hog-heat/data/heat-latest.json"

cd "$REPO_ROOT"

python3 "$SCRIPT_DIR/sync_pig_heat.py" "$@"

if git diff --quiet -- "$JSON_REL"; then
  echo "[pig-heat] No changes in $JSON_REL; skip commit."
  exit 0
fi

# Security gate: block secrets, tokens, private IPs, or local filesystem paths from entering public git history.
if git diff -- "$JSON_REL" | grep -E -i '(TIKHUB_API_KEY|Bearer[[:space:]]+[A-Za-z0-9._-]{16,}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|BEGIN [A-Z ]*PRIVATE KEY|[[:space:]"]/(root|data|etc|home)/|\b(10|192\.168)\.[0-9]+\.[0-9]+\b|\b[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\b)' >/dev/null; then
  echo "[pig-heat] ERROR: sensitive pattern detected in $JSON_REL diff! Aborting push." >&2
  exit 3
fi

STAMP="$(TZ=Asia/Shanghai date '+%Y-%m-%d %H:%M CST')"
git pull --rebase --autostash origin main
git add "$JSON_REL"
git commit -m "chore(hog-heat): scheduled data refresh ($STAMP)"
git push origin main
echo "[pig-heat] Published updated $JSON_REL at $STAMP."
