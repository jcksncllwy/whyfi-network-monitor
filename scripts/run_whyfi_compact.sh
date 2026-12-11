#!/bin/zsh
# Daily rolling compaction of data/whyfi.sqlite (see scripts/whyfi_compact.py).
# Settings can be overridden in data/whyfi.env:
#   WHYFI_COMPACT_RAW_DAYS=14     keep raw samples this many days
#   WHYFI_COMPACT_VACUUM_DOW=0    also VACUUM on this weekday (0=Sunday). Unset by default:
#                                 freed pages are reused by new samples, and VACUUM locks
#                                 the DB long enough for monitor inserts to time out.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_DIR"

if [[ -f data/whyfi.env ]]; then
  source data/whyfi.env
fi

ARGS=(--sqlite data/whyfi.sqlite --raw-days "${WHYFI_COMPACT_RAW_DAYS:-14}")
if [[ -n "${WHYFI_COMPACT_VACUUM_DOW:-}" && "$(date +%w)" == "${WHYFI_COMPACT_VACUUM_DOW}" ]]; then
  ARGS+=(--vacuum)
fi

exec /usr/bin/env python3 scripts/whyfi_compact.py "${ARGS[@]}"
