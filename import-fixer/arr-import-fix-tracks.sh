#!/usr/bin/env bash
# Lightweight wrapper for HA Sonarr v4 / Radarr v5 "Import Using Script".
# Requires only bash, curl, and jq (pre-installed in HA Community Apps).
set -u

SERVER_URL="${ARR_FIXER_URL:-http://192.168.70.156:9876/import}"

SRC="${Radarr_SourcePath:-${Sonarr_SourcePath:-${1:-}}}"
DST="${Radarr_DestinationPath:-${Sonarr_DestinationPath:-${2:-}}}"
MODE="${Radarr_TransferMode:-${Sonarr_TransferMode:-Copy}}"
LANG="${Radarr_Movie_OriginalLanguage:-${Sonarr_Series_OriginalLanguage:-eng}}"
STYPE="${Sonarr_Series_Type:-}"
TITLE="${Radarr_Movie_Title:-${Sonarr_Series_Title:-}}"

if [ -z "$SRC" ] || [ -z "$DST" ]; then
  echo "[MoveStatus] DeferMove"
  exit 0
fi

PAYLOAD="$(jq -n \
  --arg source_path "$SRC" \
  --arg destination_path "$DST" \
  --arg transfer_mode "$MODE" \
  --arg original_language "$LANG" \
  --arg series_type "$STYPE" \
  --arg title "$TITLE" \
  '{
    source_path: $source_path,
    destination_path: $destination_path,
    transfer_mode: $transfer_mode,
    original_language: $original_language,
    series_type: $series_type,
    title: $title
  }')"

RESP="$(curl -sS --connect-timeout 5 --max-time 1800 -w '\n%{http_code}' \
  -H 'Content-Type: application/json' \
  -d "$PAYLOAD" \
  "$SERVER_URL" 2>&1)"
CURL_RC=$?

if [ "$CURL_RC" -ne 0 ]; then
  echo "[WARN] arr-import-fixer unreachable (curl rc=$CURL_RC): $RESP" >&2
  echo "[MoveStatus] DeferMove"
  exit 0
fi

HTTP_CODE="${RESP##*$'\n'}"
BODY="${RESP%$'\n'*}"
BODY="${BODY%$'\n'}"

if [ "$HTTP_CODE" = "200" ]; then
  printf '%s\n' "$BODY"
  exit 0
fi

echo "[ERROR] arr-import-fixer returned HTTP $HTTP_CODE: $BODY" >&2
exit 1
