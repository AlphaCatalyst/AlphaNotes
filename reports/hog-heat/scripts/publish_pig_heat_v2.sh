#!/usr/bin/env bash
# AlphaNotes Pig-Heat V2 scheduled sync + backup + secret gate + lean git publish.
# Usage:
#   publish_pig_heat_v2.sh heat   # 09:15 CST trading-day morning heat + backup + publish
#   publish_pig_heat_v2.sh eod    # 15:15 CST trading-day close snapshot + publish
set -euo pipefail

MODE="${1:-heat}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
DATA_JSON="reports/hog-heat/data/heat-v2.json"
MANIFEST_JSON="reports/hog-heat/data/manifest.json"

cd "$REPO_ROOT"

# The timer shares the primary checkout. Never run a paid sync, export data
# or push a stale local main while a repair or another checkout is active.
if [[ "$(git branch --show-current)" != main ]] || ! git diff --quiet || ! git diff --cached --quiet; then
  echo "[pig-heat-v2] Refusing publish outside a clean main checkout." >&2
  exit 1
fi
git pull --ff-only origin main
base="$(git rev-parse HEAD)"
if [[ "$base" != "$(git rev-parse origin/main)" ]]; then
  echo "[pig-heat-v2] Local main is ahead; manual review required." >&2
  exit 1
fi

if [ "$MODE" = "heat" ]; then
  python3 "$SCRIPT_DIR/pig_heat_v2.py" sync-heat
  python3 "$SCRIPT_DIR/pig_heat_v2.py" backup
elif [ "$MODE" = "eod" ]; then
  python3 "$SCRIPT_DIR/pig_heat_v2.py" sync-eod
else
  echo "[pig-heat-v2] Unknown mode: $MODE (expected heat|eod)" >&2
  exit 2
fi

python3 "$SCRIPT_DIR/pig_heat_v2.py" verify-export
if [[ "$(git branch --show-current)" != main || "$(git rev-parse HEAD)" != "$base" ]] ||
   ! git diff --cached --quiet; then
  echo "[pig-heat-v2] Checkout changed during sync; refusing to publish." >&2
  exit 1
fi

if git diff --quiet -- "$DATA_JSON" "$MANIFEST_JSON"; then
  echo "[pig-heat-v2] No data changes; skip commit."
  exit 0
fi

# Security gate: block secrets, tokens, private IPs, or local filesystem paths.
if git diff -- "$DATA_JSON" "$MANIFEST_JSON" | grep -E -i '(TIKHUB_API_KEY|Bearer[[:space:]]+[A-Za-z0-9._-]{16,}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|BEGIN [A-Z ]*PRIVATE KEY|[[:space:]"]/(root|data|etc|home)/|\b(10|192\.168)\.[0-9]+\.[0-9]+\b)' >/dev/null; then
  echo "[pig-heat-v2] ERROR: sensitive pattern detected in diff! Aborting push." >&2
  exit 3
fi

STAMP="$(TZ=Asia/Shanghai date '+%Y-%m-%d %H:%M CST')"
git add "$DATA_JSON" "$MANIFEST_JSON"
git commit -m "chore(hog-heat): v2 ${MODE} refresh ($STAMP)"
git push origin main
echo "[pig-heat-v2] Published ${MODE} refresh at $STAMP."
