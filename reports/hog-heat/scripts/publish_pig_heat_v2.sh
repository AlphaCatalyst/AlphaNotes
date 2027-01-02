#!/usr/bin/env bash
# AlphaNotes Pig-Heat V2 scheduled sync + backup + secret gate + lean git publish.
# A-share closed days (weekends, statutory holidays; see config/trading_calendar.json)
# exit 0 before any paid request. Usage:
#   publish_pig_heat_v2.sh heat   # 09:15 CST trading-day morning heat + backup + publish
#   publish_pig_heat_v2.sh eod    # 15:15 slot; separate 16:30/16:50/17:30 CST checks
#   publish_pig_heat_v2.sh recover YYYY-MM-DD  # same-day free close; never commits or pushes
set -euo pipefail

MODE="${1:-heat}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
DATA_JSON="reports/hog-heat/data/heat-v2.json"
MANIFEST_JSON="reports/hog-heat/data/manifest.json"

cd "$REPO_ROOT"
if [[ $# -eq 0 || ( "$MODE" != heat && "$MODE" != eod && "$MODE" != recover ) ]]; then
  echo "Expected heat | eod | recover YYYY-MM-DD" >&2
  exit 2
fi
exec 9>"${PIG_HEAT_DATA_DIR:?}/db/.pig_publish.lock"
flock -n 9

today="$(TZ=Asia/Shanghai date +%F)"

if [[ "$MODE" != recover ]]; then
  # Exchange-holiday gate: runs before any paid collection, git sync or publish.
  rc=0
  python3 "$SCRIPT_DIR/trading_calendar.py" gate --date "$today" || rc=$?
  if ((rc == 20)); then
    echo "[pig-heat-v2] A股休市 ($today)，跳过付费采集与发布。"
    exit 0
  fi
  if ((rc)); then exit "$rc"; fi
fi

# The timer shares the primary checkout. Never run a paid sync, export data
# or push a stale local main while a repair or another checkout is active.
if [[ "$(git branch --show-current)" != main ]] || ! git diff --quiet || ! git diff --cached --quiet; then
  echo "[pig-heat-v2] Refusing publish outside a clean main checkout." >&2
  exit 1
fi
if [[ "$MODE" == recover ]]; then
  if [[ "${2:-}" != "$today" || "$(TZ=Asia/Shanghai date +%H%M)" < 1630 ]]; then
    echo "Recovery requires today's Shanghai date after 16:30; refusing stale or forming day." >&2
    exit 2
  fi
  [[ -s "$PIG_HEAT_DATA_DIR/db/pig_heat.sqlite3" ]]
fi
if [[ "$MODE" == eod ]]; then
  clock="$(TZ=Asia/Shanghai date +%H%M)"
  case "$clock" in
    151[5-9]) exec python3 "$SCRIPT_DIR/pig_heat_v2.py" sync-intraday --force ;;
    163[0-9]|165[0-9]|173[0-9]) ;; # one check per systemd activation
    *) echo "[pig-heat-v2] Outside EOD trigger windows: $clock"; exit 1 ;;
  esac
fi
git pull --ff-only origin main
base="$(git rev-parse HEAD)"
if [[ "$base" != "$(git rev-parse origin/main)" ]]; then
  echo "[pig-heat-v2] Local main is ahead; manual review required." >&2
  exit 1
fi

stage="$(mktemp -d)"
trap 'rm -rf -- "$stage"' EXIT
if [ "$MODE" = "heat" ]; then
  rc=0
  python3 "$SCRIPT_DIR/pig_heat_v2.py" sync-heat --export-dir "$stage" || rc=$?
  # Never lose the daily backup when a collection or validation gate fails.
  python3 "$SCRIPT_DIR/pig_heat_v2.py" backup
  if ((rc)); then exit "$rc"; fi
else
  if [[ "$MODE" == eod && "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["watermarks"]["market_daily"])' "$MANIFEST_JSON")" == "$today" ]]; then
    python3 "$SCRIPT_DIR/pig_heat_v2.py" verify-export
    echo "[pig-heat-v2] $today already published; no further collection."
    exit 0
  fi
  rc=0
  python3 "$SCRIPT_DIR/pig_heat_v2.py" sync-eod --export-dir "$stage" || rc=$?
  if ((rc == 75)) && [[ "$MODE" == eod && "$clock" != 173? ]]; then
    echo "[pig-heat-v2] Still settling; no publication. Next independent timer will recheck." >&2
    exit 0
  fi
  if ((rc)); then exit "$rc"; fi
fi

python3 "$SCRIPT_DIR/pig_heat_v2.py" verify-export --export-dir "$stage"
if [[ "$(git branch --show-current)" != main || "$(git rev-parse HEAD)" != "$base" ]] ||
   ! git diff --cached --quiet || ! git diff --quiet; then
  echo "[pig-heat-v2] Checkout changed during sync; refusing to publish." >&2
  exit 1
fi
# Scan the entire validated pair, including for manual recovery, before
# touching the checkout. An unreadable file must also block publication.
if grep -E -i '(TIKHUB_API_KEY|Bearer[[:space:]]+[A-Za-z0-9._-]{16,}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|BEGIN [A-Z ]*PRIVATE KEY|[[:space:]"]/(root|data|etc|home)/|\b(10|192\.168)\.[0-9]+\.[0-9]+\b)' "$stage/heat-v2.json" "$stage/manifest.json" >/dev/null; then
  echo "[pig-heat-v2] ERROR: sensitive pattern detected in export!" >&2
  exit 3
else
  [[ $? == 1 ]] || exit 3
fi
if [[ "$MODE" == recover ]]; then
  python3 -c 'import json,sys; sys.exit(json.load(open(sys.argv[1]))["watermarks"]["market_daily"] != sys.argv[2])' "$stage/manifest.json" "$today"
  backup="$PIG_HEAT_DATA_DIR/backups/daily/pig-heat-${today//-/}.tar.gz"
  if [[ -f "$backup" ]]; then
    (cd "$(dirname "$backup")" && sha256sum --check "$(basename "$backup").sha256")
  else
    python3 "$SCRIPT_DIR/pig_heat_v2.py" backup --verify-restore
  fi
  out="$(mktemp -d "$PIG_HEAT_DATA_DIR/exports/verified-$today.XXXXXX")"
  install -m 0644 "$stage/heat-v2.json" "$stage/manifest.json" "$out/"
  echo "[pig-heat-v2] Verified recovery (not published): $out"
  exit 0
fi
install -m 0644 "$stage/heat-v2.json" "$DATA_JSON"
install -m 0644 "$stage/manifest.json" "$MANIFEST_JSON"

if git diff --quiet -- "$DATA_JSON" "$MANIFEST_JSON"; then
  echo "[pig-heat-v2] No data changes; skip commit."
  exit 0
fi

STAMP="$(TZ=Asia/Shanghai date '+%Y-%m-%d %H:%M CST')"
git add "$DATA_JSON" "$MANIFEST_JSON"
git commit -m "chore(hog-heat): v2 ${MODE} refresh ($STAMP)"
git push origin main
echo "[pig-heat-v2] Published ${MODE} refresh at $STAMP."
