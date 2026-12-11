#!/usr/bin/env python3
"""Re-apply changed anomaly rules to an already-compacted region, using a backup.

Compaction keeps anomaly rows forever, and rows it deleted can't come back from
the live DB alone. After an anomaly rule changes, this script makes the live
compacted region match what the new rules would have produced. It needs a copy
of a pre-compaction backup that has been compacted under the new rules up to the
same watermark:

    cp -c data/whyfi.sqlite.bak-pre-compact-YYYYMMDD /tmp/derived.sqlite
    scripts/whyfi_compact.py --sqlite /tmp/derived.sqlite --until-epoch <live watermark>
    # stop the monitor (this takes the write lock for a while), then:
    scripts/whyfi_rederive.py --live data/whyfi.sqlite --derived /tmp/derived.sqlite [--dry-run]

Steps:
1. Preflight: the watermarks match, and every rollup row matches on all
   statistics except anomaly_count. This also re-verifies the live rollups
   against the backup.
2. In one transaction on the live DB:
   - restore rows (and their details) that the new rules keep but the old rules
     deleted, from the derived copy, with the same ids
   - delete rows that no longer qualify, and their details
   - replace sample_anomalies and the rollups for the region
3. Verify, before committing, that the live region now matches the derived copy
   exactly: samples, details, anomaly reasons and rollups (EXCEPT in both
   directions). Any difference rolls back.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import whyfi_store  # noqa: E402

SAMPLE_COLUMNS = "id, timestamp, timestamp_epoch, network_id, cycle, probe, target, ok, latency_ms, detail, created_at"
DETAIL_COLUMNS = "sample_id, key, value, value_num"
ROLLUP_STATS = (
    "hour_epoch, hour_start, IFNULL(network_id, 0), probe, target, sample_count, ok_count, failure_count, "
    "latency_count, latency_min, latency_max, latency_avg, latency_p50, latency_p95"
)
ROLLUP_COLUMNS = (
    "hour_epoch, hour_start, network_id, probe, target, sample_count, ok_count, failure_count, anomaly_count, "
    "latency_count, latency_min, latency_max, latency_avg, latency_p50, latency_p95"
)


class RederiveError(RuntimeError):
    pass


def _count(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> int:
    return int(conn.execute(sql, params).fetchone()[0])


def _symmetric_difference(conn: sqlite3.Connection, left: str, right: str, params: tuple = ()) -> int:
    """Rows in left but not right, plus rows in right but not left."""
    a = _count(conn, f"SELECT COUNT(*) FROM ({left} EXCEPT {right})", params + params)
    b = _count(conn, f"SELECT COUNT(*) FROM ({right} EXCEPT {left})", params + params)
    return a + b


def rederive(live: sqlite3.Connection, derived_path: Path, dry_run: bool = False) -> dict[str, int]:
    live.isolation_level = None
    live.execute("ATTACH DATABASE ? AS d", (str(derived_path),))
    try:
        return _rederive(live, dry_run)
    finally:
        if live.in_transaction:
            live.execute("ROLLBACK")
        live.execute("DETACH DATABASE d")


def _rederive(live: sqlite3.Connection, dry_run: bool) -> dict[str, int]:
    key = whyfi_store.COMPACTED_THROUGH_KEY
    live_w = live.execute("SELECT value FROM main.metadata WHERE key = ?", (key,)).fetchone()
    derived_w = live.execute("SELECT value FROM d.metadata WHERE key = ?", (key,)).fetchone()
    if not live_w or not derived_w:
        raise RederiveError("both databases must have a compaction watermark")
    if float(live_w[0]) != float(derived_w[0]):
        raise RederiveError(f"watermarks differ: live {live_w[0]} vs derived {derived_w[0]}")
    w = float(live_w[0])

    # 1. Preflight: the rollup statistics must agree; only anomaly_count may differ.
    diff = _symmetric_difference(
        live,
        f"SELECT {ROLLUP_STATS} FROM main.sample_rollups_hourly WHERE hour_epoch < ?",
        f"SELECT {ROLLUP_STATS} FROM d.sample_rollups_hourly WHERE hour_epoch < ?",
        (w,),
    )
    if diff:
        raise RederiveError(f"{diff} rollup rows differ in statistics; refusing to touch the live DB")

    began = time.time()
    live.execute("BEGIN IMMEDIATE")
    live.execute("CREATE TEMP TABLE new_ids AS SELECT id FROM d.samples WHERE timestamp_epoch < ?", (w,))
    live.execute("CREATE TEMP TABLE old_ids AS SELECT id FROM main.samples WHERE timestamp_epoch < ?", (w,))
    live.execute("CREATE TEMP TABLE restore_ids AS SELECT id FROM new_ids EXCEPT SELECT id FROM old_ids")
    live.execute("CREATE TEMP TABLE drop_ids AS SELECT id FROM old_ids EXCEPT SELECT id FROM new_ids")
    live.execute("CREATE INDEX temp.restore_ids_id ON restore_ids(id)")
    live.execute("CREATE INDEX temp.drop_ids_id ON drop_ids(id)")
    stats = {
        "old_kept": _count(live, "SELECT COUNT(*) FROM old_ids"),
        "new_kept": _count(live, "SELECT COUNT(*) FROM new_ids"),
        "restored": _count(live, "SELECT COUNT(*) FROM restore_ids"),
        "dropped": _count(live, "SELECT COUNT(*) FROM drop_ids"),
    }

    # 2. Apply.
    live.execute(
        f"INSERT INTO main.samples({SAMPLE_COLUMNS}) SELECT {SAMPLE_COLUMNS} FROM d.samples "
        "WHERE id IN (SELECT id FROM restore_ids)"
    )
    live.execute(
        f"INSERT INTO main.sample_details({DETAIL_COLUMNS}) SELECT {DETAIL_COLUMNS} FROM d.sample_details "
        "WHERE sample_id IN (SELECT id FROM restore_ids)"
    )
    stats["details_dropped"] = live.execute(
        "DELETE FROM main.sample_details WHERE sample_id IN (SELECT id FROM drop_ids)"
    ).rowcount
    live.execute("DELETE FROM main.samples WHERE id IN (SELECT id FROM drop_ids)")
    live.execute("DELETE FROM main.sample_anomalies WHERE sample_id IN (SELECT id FROM old_ids)")
    live.execute(
        "INSERT INTO main.sample_anomalies(sample_id, reasons, compacted_at) "
        "SELECT sample_id, reasons, compacted_at FROM d.sample_anomalies WHERE sample_id IN (SELECT id FROM new_ids)"
    )
    live.execute("DELETE FROM main.sample_rollups_hourly WHERE hour_epoch < ?", (w,))
    live.execute(
        f"INSERT INTO main.sample_rollups_hourly({ROLLUP_COLUMNS}) SELECT {ROLLUP_COLUMNS} "
        "FROM d.sample_rollups_hourly WHERE hour_epoch < ?",
        (w,),
    )

    # 3. Verify the region now matches the derived copy exactly.
    checks = {
        "samples": _symmetric_difference(
            live,
            f"SELECT {SAMPLE_COLUMNS} FROM main.samples WHERE timestamp_epoch < ?",
            f"SELECT {SAMPLE_COLUMNS} FROM d.samples WHERE timestamp_epoch < ?",
            (w,),
        ),
        "details": _symmetric_difference(
            live,
            f"SELECT {DETAIL_COLUMNS} FROM main.sample_details WHERE sample_id IN (SELECT id FROM new_ids UNION SELECT id FROM old_ids) AND ? IS NOT NULL",
            f"SELECT {DETAIL_COLUMNS} FROM d.sample_details WHERE sample_id IN (SELECT id FROM new_ids) AND ? IS NOT NULL",
            (w,),
        ),
        "anomalies": _symmetric_difference(
            live,
            "SELECT sample_id, reasons FROM main.sample_anomalies WHERE ? IS NOT NULL",
            "SELECT sample_id, reasons FROM d.sample_anomalies WHERE ? IS NOT NULL",
            (w,),
        ),
        "rollups": _symmetric_difference(
            live,
            f"SELECT {ROLLUP_COLUMNS} FROM main.sample_rollups_hourly WHERE hour_epoch < ?",
            f"SELECT {ROLLUP_COLUMNS} FROM d.sample_rollups_hourly WHERE hour_epoch < ?",
            (w,),
        ),
        "orphan_anomalies": _count(
            live,
            "SELECT COUNT(*) FROM main.sample_anomalies a WHERE NOT EXISTS (SELECT 1 FROM main.samples s WHERE s.id = a.sample_id)",
        ),
        "unexplained_raw": _count(
            live,
            "SELECT COUNT(*) FROM main.samples s WHERE s.timestamp_epoch < ? "
            "AND NOT EXISTS (SELECT 1 FROM main.sample_anomalies a WHERE a.sample_id = s.id)",
            (w,),
        ),
    }
    bad = {name: value for name, value in checks.items() if value}
    if bad:
        raise RederiveError(f"post-apply verification failed, rolled back: {bad}")

    live.execute("ROLLBACK" if dry_run else "COMMIT")
    stats["seconds"] = int(time.time() - began)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--live", type=Path, required=True)
    parser.add_argument("--derived", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true", help="apply and verify, then roll back")
    args = parser.parse_args(argv)
    for path in (args.live, args.derived):
        if not path.exists():
            print(f"missing {path}", file=sys.stderr)
            return 1
    conn = sqlite3.connect(args.live, timeout=60, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=60000")
    try:
        stats = rederive(conn, args.derived, dry_run=args.dry_run)
    except RederiveError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(("DRY RUN " if args.dry_run else "") + " ".join(f"{k}={v}" for k, v in stats.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
