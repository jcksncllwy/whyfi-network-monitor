#!/bin/zsh
# Daily rolling compaction of data/whyfi.sqlite (see scripts/whyfi_compact.py).
# Runs alongside the monitor. It does not VACUUM, because VACUUM holds the write
# lock longer than the monitor waits; freed pages are reused by new samples.
# Override in data/whyfi.env:
#   WHYFI_COMPACT_RAW_DAYS=14     keep raw samples this many days
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$PROJECT_DIR"

if [[ -f data/whyfi.env ]]; then
  source data/whyfi.env
fi

exec /usr/bin/env python3 scripts/whyfi_compact.py --sqlite data/whyfi.sqlite --raw-days "${WHYFI_COMPACT_RAW_DAYS:-14}"
