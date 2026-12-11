#!/usr/bin/env python3
"""Rolling compaction for the Whyfi SQLite store.

The monitor writes ~75k samples (and ~265k sample_details rows) per day and
never deletes anything, so the database grows without bound. This module keeps
the store useful without losing what matters:

* Raw samples and details newer than ``raw_days`` (default 14) are untouched.
* Older samples are rolled up, one hour at a time, into ``sample_rollups_hourly``
  (per hour, probe, target and network): count, ok/failure counts, and latency
  min/max/avg/p50/p95.
* Raw rows that are anomalies are kept forever, with their details, and their
  reasons are recorded in ``sample_anomalies``. ``anomaly_reasons()`` holds the
  rules, and ``AnomalyRules`` makes them configurable.
* Everything else in the compacted hour is deleted.

Each hour is compacted in its own transaction. Row counts are verified before
the transaction commits; on any mismatch it rolls back and the run aborts. A
``compacted_through`` watermark in ``metadata`` keeps reruns from rolling up
the same hour twice. That matters because kept anomaly rows stay in the
``samples`` table.

Usage:
    scripts/whyfi_compact.py --sqlite data/whyfi.sqlite            # daily job
    scripts/whyfi_compact.py --sqlite data/whyfi.sqlite --dry-run  # report only
    scripts/whyfi_compact.py --sqlite data/whyfi.sqlite --vacuum   # also reclaim space
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import math
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))

import whyfi_store  # noqa: E402


HOUR = 3600
WATERMARK_KEY = whyfi_store.COMPACTED_THROUGH_KEY
DEFAULT_RAW_DAYS = 14.0


# --------------------------------------------------------------------------
# Anomaly rules
# --------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class AnomalyRules:
    """What makes a raw sample worth keeping forever.

    Every rule can be turned off or retuned here; ``anomaly_reasons`` is the only
    place they are applied.
    """

    # ok=0 rows: probe failures, timeouts, DNS errors, HTTP errors, missing tools.
    keep_failures: bool = True

    # Absolute latency ceilings (ms), matched by exact probe name, then by the
    # longest probe-name prefix (so "http_timing4" falls under "http_timing").
    latency_threshold_ms: dict[str, float] = dataclasses.field(
        default_factory=lambda: {
            "ping": 150.0,
            "ping_burst": 150.0,
            "dns": 300.0,
            "http": 2000.0,
            "video_segment": 5000.0,
        }
    )
    default_latency_threshold_ms: float | None = 2000.0

    # The absolute thresholds above always apply. They catch hours that are bad
    # throughout, which no relative rule can.

    # Spikes relative to the bucket median: keep if
    #   latency > max(p50 * spike_over_p50_multiplier, p50 + spike_min_delta_ms)
    # The median isn't moved by the tail, so this still catches spikes when they
    # are more than 5% of an hour, and keeps nothing in a quiet hour. Buckets
    # smaller than spike_min_samples use only the absolute threshold.
    keep_latency_spikes: bool = True
    spike_over_p50_multiplier: float = 3.0
    spike_min_delta_ms: float = 50.0
    spike_min_samples: int = 20

    # Opt-in (--p95): latency above its bucket's p95. Off by default because it
    # keeps about 5% of every bucket by construction, anomalous or not.
    keep_above_p95: bool = False
    p95_multiplier: float = 1.0
    p95_min_samples: int = 20

    # ping_burst rows with loss_pct above this.
    max_loss_pct: float = 0.0

    # HTTP status codes at or above this (http_code detail key).
    http_error_status: int = 400

    # Error words in an ok=1 row's detail text. "error" alone is left out on
    # purpose, because usage rows carry rx_errors=/tx_errors= counters.
    error_detail_pattern: str = r"\b(timeout|timed out|servfail|nxdomain|refused|unreachable|no route)\b"

    # Interface error counters (usage rows) that moved during the sample.
    keep_interface_errors: bool = True

    # Wi-Fi signal weaker than this (dBm) in wifi_association state rows.
    weak_rssi_dbm: float | None = -80.0

    # Monitor loop stalls: cycle started this many seconds later than scheduled
    # (sleep/wake, CPU starvation).
    monitor_gap_s: float | None = 60.0

    # State rows whose identity differs from the previous row for the same
    # target: roams, DNS server, gateway or IP changes. Per state target, the
    # detail keys that define identity. Targets not listed compare by full
    # detail. Prefix match on target (e.g. "interface:" or "gateway_mac:").
    keep_state_changes: bool = True
    state_identity_keys: dict[str, tuple[str, ...]] = dataclasses.field(
        default_factory=lambda: {
            # The monitor emits no ssid key in wifi_association rows, so roams are
            # identified by BSSID/channel/PHY/interface.
            "wifi_association": ("bssid", "channel", "phy", "interface"),
        }
    )

    # The first sample after the network profile changes (any probe).
    keep_network_changes: bool = True

    # Probes that are always kept, e.g. manual annotations from mark_event.py.
    always_keep_probes: frozenset[str] = frozenset({"manual_event"})

    def latency_threshold_for(self, probe: str) -> float | None:
        if probe in self.latency_threshold_ms:
            return self.latency_threshold_ms[probe]
        best: str | None = None
        for prefix in self.latency_threshold_ms:
            if probe.startswith(prefix) and (best is None or len(prefix) > len(best)):
                best = prefix
        if best is not None:
            return self.latency_threshold_ms[best]
        return self.default_latency_threshold_ms


DEFAULT_RULES = AnomalyRules()


@dataclasses.dataclass
class SampleContext:
    """What anomaly_reasons needs beyond the row itself."""

    # p50/p95 of the row's hourly rollup bucket, or None if the bucket is
    # smaller than the rule's minimum or has no latencies.
    bucket_p50: float | None = None
    bucket_p95: float | None = None
    # Identity of the previous state row for this target (None = unknown or first).
    previous_state_identity: str | None = None
    # network_id of the previous sample (any probe); None = unknown.
    previous_network_id: int | None = None


def state_identity(target: str, detail: str, rules: AnomalyRules = DEFAULT_RULES) -> str:
    keys: tuple[str, ...] | None = None
    for prefix, candidate in rules.state_identity_keys.items():
        if target == prefix or target.startswith(prefix):
            keys = candidate
            break
    if keys is None:
        return detail
    parsed = whyfi_store.parse_detail(detail)
    return ",".join(f"{key}={parsed.get(key, '')}" for key in keys)


def anomaly_reasons(
    row: dict[str, object],
    context: SampleContext,
    rules: AnomalyRules = DEFAULT_RULES,
) -> list[str]:
    """Return why a raw sample should be kept forever ([] = safe to roll up).

    ``row`` needs probe, target, ok, latency_ms, detail and network_id.
    """
    reasons: list[str] = []
    probe = str(row["probe"])
    target = str(row["target"])
    detail = str(row.get("detail") or "")
    latency = row.get("latency_ms")
    latency = float(latency) if latency is not None else None
    parsed = whyfi_store.parse_detail(detail)

    if probe in rules.always_keep_probes:
        reasons.append("always_keep")

    if rules.keep_failures and not row["ok"]:
        reasons.append("failure")
    elif rules.error_detail_pattern and re.search(rules.error_detail_pattern, detail, re.IGNORECASE):
        reasons.append("error_detail")

    if latency is not None:
        threshold = rules.latency_threshold_for(probe)
        if threshold is not None and latency > threshold:
            reasons.append("latency_threshold")
        if rules.keep_latency_spikes and context.bucket_p50 is not None:
            p50 = context.bucket_p50
            if latency > max(p50 * rules.spike_over_p50_multiplier, p50 + rules.spike_min_delta_ms):
                reasons.append("latency_spike")
        if (
            rules.keep_above_p95
            and context.bucket_p95 is not None
            and latency > context.bucket_p95 * rules.p95_multiplier
        ):
            reasons.append("latency_above_p95")

    loss = whyfi_store.float_or_none(parsed.get("loss_pct"))
    if loss is not None and loss > rules.max_loss_pct:
        reasons.append("packet_loss")

    status = whyfi_store.float_or_none(parsed.get("http_code"))
    if status is not None and status >= rules.http_error_status:
        reasons.append("http_status")

    if rules.keep_interface_errors and probe == "usage":
        for key in ("rx_error_delta", "tx_error_delta"):
            value = whyfi_store.float_or_none(parsed.get(key))
            if value is not None and value > 0:
                reasons.append("interface_errors")
                break

    if probe == "state" and target == "wifi_association" and rules.weak_rssi_dbm is not None:
        rssi = whyfi_store.float_or_none(parsed.get("rssi"))
        if rssi is not None and rssi < rules.weak_rssi_dbm:
            reasons.append("weak_signal")

    if probe == "monitor" and rules.monitor_gap_s is not None:
        gap = whyfi_store.float_or_none(parsed.get("cycle_start_gap_over_interval_s"))
        if gap is not None and gap > rules.monitor_gap_s:
            reasons.append("monitor_gap")

    if rules.keep_state_changes and probe == "state" and context.previous_state_identity is not None:
        if state_identity(target, detail, rules) != context.previous_state_identity:
            reasons.append("state_change")

    network_id = row.get("network_id")
    if (
        rules.keep_network_changes
        and network_id is not None
        and context.previous_network_id is not None
        and int(network_id) != int(context.previous_network_id)
    ):
        reasons.append("network_change")

    return reasons


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sample_rollups_hourly (
          hour_epoch INTEGER NOT NULL,
          hour_start TEXT NOT NULL,
          network_id INTEGER,
          probe TEXT NOT NULL,
          target TEXT NOT NULL,
          sample_count INTEGER NOT NULL,
          ok_count INTEGER NOT NULL,
          failure_count INTEGER NOT NULL,
          anomaly_count INTEGER NOT NULL,
          latency_count INTEGER NOT NULL,
          latency_min REAL,
          latency_max REAL,
          latency_avg REAL,
          latency_p50 REAL,
          latency_p95 REAL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_rollups_hourly_key
          ON sample_rollups_hourly(hour_epoch, probe, target, IFNULL(network_id, 0));
        CREATE INDEX IF NOT EXISTS idx_rollups_hourly_probe_target
          ON sample_rollups_hourly(probe, target, hour_epoch);

        CREATE TABLE IF NOT EXISTS sample_anomalies (
          sample_id INTEGER PRIMARY KEY REFERENCES samples(id) ON DELETE CASCADE,
          reasons TEXT NOT NULL,
          compacted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    conn.commit()


# --------------------------------------------------------------------------
# Stats helpers
# --------------------------------------------------------------------------


def percentile(sorted_values: Sequence[float], fraction: float) -> float | None:
    """Linear-interpolated percentile (same as numpy's default method)."""
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    position = (len(sorted_values) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(sorted_values[lower])
    weight = position - lower
    return float(sorted_values[lower]) * (1 - weight) + float(sorted_values[upper]) * weight


def floor_hour(epoch: float) -> int:
    return int(epoch // HOUR) * HOUR


def iso_hour(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Compaction
# --------------------------------------------------------------------------


class CompactionError(RuntimeError):
    pass


@dataclasses.dataclass
class CompactionStats:
    hours_processed: int = 0
    samples_read: int = 0
    samples_kept: int = 0
    samples_deleted: int = 0
    details_deleted: int = 0
    rollup_rows: int = 0
    reasons: dict[str, int] = dataclasses.field(default_factory=dict)
    watermark_start: int | None = None
    watermark_end: int | None = None
    dry_run: bool = False

    def summary(self) -> str:
        reasons = ",".join(f"{key}={value}" for key, value in sorted(self.reasons.items())) or "-"
        span = "-"
        if self.watermark_start is not None and self.watermark_end is not None:
            span = f"{iso_hour(self.watermark_start)}..{iso_hour(self.watermark_end)}"
        return (
            f"{'DRY RUN ' if self.dry_run else ''}hours={self.hours_processed} read={self.samples_read} "
            f"kept={self.samples_kept} deleted={self.samples_deleted} details_deleted={self.details_deleted} "
            f"rollups={self.rollup_rows} span={span} reasons[{reasons}]"
        )


class _Carry:
    """Running state across hours: last state identity per target and last network."""

    def __init__(self, conn: sqlite3.Connection, rules: AnomalyRules) -> None:
        self.conn = conn
        self.rules = rules
        self.state: dict[str, str | None] = {}
        self.network_id: int | None = None
        self.network_loaded = False

    def previous_state(self, target: str, before_epoch: float) -> str | None:
        if target not in self.state:
            # Rows deleted by earlier runs all matched the last surviving row's
            # identity (a change would have been kept), so the newest surviving
            # row before this point is the identity in effect.
            row = self.conn.execute(
                """
                SELECT detail FROM samples
                WHERE probe = 'state' AND target = ? AND timestamp_epoch < ?
                ORDER BY timestamp_epoch DESC, id DESC LIMIT 1
                """,
                (target, before_epoch),
            ).fetchone()
            self.state[target] = state_identity(target, row[0], self.rules) if row else None
        return self.state[target]

    def previous_network(self, before_epoch: float) -> int | None:
        if not self.network_loaded:
            row = self.conn.execute(
                """
                SELECT network_id FROM samples
                WHERE network_id IS NOT NULL AND timestamp_epoch < ?
                ORDER BY timestamp_epoch DESC, id DESC LIMIT 1
                """,
                (before_epoch,),
            ).fetchone()
            self.network_id = int(row[0]) if row else None
            self.network_loaded = True
        return self.network_id


def _read_watermark(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (WATERMARK_KEY,)).fetchone()
    return int(float(row[0])) if row else None


def compact(
    conn: sqlite3.Connection,
    raw_days: float = DEFAULT_RAW_DAYS,
    now: float | None = None,
    rules: AnomalyRules = DEFAULT_RULES,
    dry_run: bool = False,
    max_hours: int | None = None,
    log: Callable[[str], None] | None = None,
    until_epoch: float | None = None,
) -> CompactionStats:
    """Roll up and prune every whole hour older than ``raw_days`` that has not been compacted yet.

    ``until_epoch`` overrides the cutoff, floored to the hour; it is used to
    re-derive a region against a backup.

    Note: this sets ``conn.row_factory = sqlite3.Row`` and ``conn.isolation_level
    = None`` (autocommit; transactions are explicit, one per hour) on the
    caller's connection, and commits any transaction already open.
    """
    conn.row_factory = sqlite3.Row
    if conn.in_transaction:
        conn.commit()
    conn.isolation_level = None
    ensure_schema(conn)
    now = time.time() if now is None else now
    cutoff = floor_hour(until_epoch) if until_epoch is not None else floor_hour(now - raw_days * 86400)

    start = _read_watermark(conn)
    if start is None:
        row = conn.execute("SELECT MIN(timestamp_epoch) FROM samples WHERE timestamp_epoch IS NOT NULL").fetchone()
        if row is None or row[0] is None:
            return CompactionStats(dry_run=dry_run)
        start = floor_hour(row[0])

    stats = CompactionStats(dry_run=dry_run, watermark_start=start, watermark_end=start)
    carry = _Carry(conn, rules)
    hour = start
    while hour < cutoff:
        if max_hours is not None and stats.hours_processed >= max_hours:
            break
        # Skip long empty gaps (laptop off) without a transaction per empty hour.
        next_row = conn.execute(
            "SELECT MIN(timestamp_epoch) FROM samples WHERE timestamp_epoch >= ? AND timestamp_epoch < ?",
            (hour, cutoff),
        ).fetchone()
        if next_row[0] is None:
            hour = cutoff
            if not dry_run:
                _set_watermark(conn, hour)
            break
        if next_row[0] >= hour + HOUR:
            hour = floor_hour(next_row[0])
        try:
            _compact_hour(conn, hour, carry, rules, stats, dry_run)
        except sqlite3.IntegrityError as exc:
            raise CompactionError(
                f"rollup rows already exist for hour {iso_hour(hour)} ({exc}); "
                f"the {WATERMARK_KEY} watermark may have been lost or rewound"
            ) from exc
        stats.hours_processed += 1
        hour += HOUR
        stats.watermark_end = hour
        if log and stats.hours_processed % 168 == 0:
            log(f"progress through {iso_hour(hour)}: {stats.summary()}")
    stats.watermark_end = hour
    return stats


def _set_watermark(conn: sqlite3.Connection, epoch: int) -> None:
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
            (WATERMARK_KEY, str(epoch)),
        )


def _compact_hour(
    conn: sqlite3.Connection,
    hour: int,
    carry: _Carry,
    rules: AnomalyRules,
    stats: CompactionStats,
    dry_run: bool,
) -> None:
    end = hour + HOUR
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT id, timestamp_epoch, network_id, probe, target, ok, latency_ms, detail
                FROM samples
                WHERE timestamp_epoch >= ? AND timestamp_epoch < ?
                ORDER BY timestamp_epoch, id
                """,
                (hour, end),
            )
        ]

        # Group into rollup buckets.
        buckets: dict[tuple[str, str, int | None], list[dict[str, object]]] = {}
        for row in rows:
            buckets.setdefault((row["probe"], row["target"], row["network_id"]), []).append(row)
        bucket_latencies: dict[tuple[str, str, int | None], list[float]] = {
            key: sorted(float(r["latency_ms"]) for r in members if r["latency_ms"] is not None)
            for key, members in buckets.items()
        }
        bucket_p50 = {
            key: (percentile(values, 0.50) if len(values) >= rules.spike_min_samples else None)
            for key, values in bucket_latencies.items()
        }
        bucket_p95 = {
            key: (percentile(values, 0.95) if len(values) >= rules.p95_min_samples else None)
            for key, values in bucket_latencies.items()
        }

        # Classify in time order so state and network carry are correct.
        keep: dict[int, list[str]] = {}
        for row in rows:
            key = (row["probe"], row["target"], row["network_id"])
            context = SampleContext(
                bucket_p50=bucket_p50[key],
                bucket_p95=bucket_p95[key],
                previous_state_identity=(
                    carry.previous_state(row["target"], hour) if row["probe"] == "state" else None
                ),
                previous_network_id=carry.previous_network(hour),
            )
            reasons = anomaly_reasons(row, context, rules)
            if reasons:
                keep[int(row["id"])] = reasons
                for reason in reasons:
                    stats.reasons[reason] = stats.reasons.get(reason, 0) + 1
            if row["probe"] == "state":
                carry.state[row["target"]] = state_identity(row["target"], row["detail"], rules)
            if row["network_id"] is not None:
                carry.network_id = int(row["network_id"])

        # Rollups.
        rollups = []
        for key, members in buckets.items():
            probe, target, network_id = key
            values = bucket_latencies[key]
            ok_count = sum(1 for r in members if r["ok"])
            rollups.append(
                (
                    hour,
                    iso_hour(hour),
                    network_id,
                    probe,
                    target,
                    len(members),
                    ok_count,
                    len(members) - ok_count,
                    sum(1 for r in members if int(r["id"]) in keep),
                    len(values),
                    values[0] if values else None,
                    values[-1] if values else None,
                    (sum(values) / len(values)) if values else None,
                    percentile(values, 0.50),
                    percentile(values, 0.95),
                )
            )
        conn.executemany(
            """
            INSERT INTO sample_rollups_hourly(
              hour_epoch, hour_start, network_id, probe, target, sample_count, ok_count, failure_count,
              anomaly_count, latency_count, latency_min, latency_max, latency_avg, latency_p50, latency_p95)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rollups,
        )
        conn.executemany(
            "INSERT OR REPLACE INTO sample_anomalies(sample_id, reasons) VALUES (?, ?)",
            [(sample_id, ",".join(reasons)) for sample_id, reasons in keep.items()],
        )

        drop_ids = [int(r["id"]) for r in rows if int(r["id"]) not in keep]
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS compact_drop(id INTEGER PRIMARY KEY)")
        conn.execute("DELETE FROM temp.compact_drop")
        conn.executemany("INSERT INTO temp.compact_drop(id) VALUES (?)", ((i,) for i in drop_ids))
        details_deleted = conn.execute(
            "DELETE FROM sample_details WHERE sample_id IN (SELECT id FROM temp.compact_drop)"
        ).rowcount
        samples_deleted = conn.execute(
            "DELETE FROM samples WHERE id IN (SELECT id FROM temp.compact_drop)"
        ).rowcount

        # Verify before committing.
        rolled = conn.execute(
            "SELECT COALESCE(SUM(sample_count), 0) FROM sample_rollups_hourly WHERE hour_epoch = ?",
            (hour,),
        ).fetchone()[0]
        remaining = conn.execute(
            "SELECT COUNT(*) FROM samples WHERE timestamp_epoch >= ? AND timestamp_epoch < ?",
            (hour, end),
        ).fetchone()[0]
        orphans = conn.execute(
            "SELECT COUNT(*) FROM sample_details WHERE sample_id IN (SELECT id FROM temp.compact_drop)"
        ).fetchone()[0]
        problems = []
        if rolled != len(rows):
            problems.append(f"rollup count {rolled} != rows read {len(rows)}")
        if samples_deleted != len(drop_ids):
            problems.append(f"deleted {samples_deleted} != planned {len(drop_ids)}")
        if remaining != len(keep):
            problems.append(f"remaining {remaining} != kept {len(keep)}")
        if orphans:
            problems.append(f"{orphans} orphaned detail rows")
        if problems:
            raise CompactionError(f"verification failed for hour {iso_hour(hour)}: " + "; ".join(problems))

        conn.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
            (WATERMARK_KEY, str(end)),
        )
        if dry_run:
            conn.execute("ROLLBACK")
        else:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    stats.samples_read += len(rows)
    stats.samples_kept += len(keep)
    stats.samples_deleted += samples_deleted
    stats.details_deleted += details_deleted
    stats.rollup_rows += len(rollups)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def open_db(path: Path) -> sqlite3.Connection:
    # isolation_level=None: this module manages transactions explicitly.
    conn = sqlite3.connect(path, timeout=60, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=60000")
    return conn


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sqlite", type=Path, default=Path("data/whyfi.sqlite"))
    parser.add_argument("--raw-days", type=float, default=DEFAULT_RAW_DAYS, help="keep raw rows this recent (default 14)")
    parser.add_argument("--dry-run", action="store_true", help="classify and verify, then roll back")
    parser.add_argument("--max-hours", type=int, default=None, help="stop after this many hours")
    parser.add_argument("--vacuum", action="store_true",
                        help="VACUUM afterwards. Stop the monitor first: VACUUM holds the write lock longer than its 30 s wait")
    parser.add_argument("--p95", action="store_true", help="also keep rows above their bucket p95 (opt-in; keeps ~5%% of every bucket)")
    parser.add_argument("--until-epoch", type=float, default=None, help="compact only hours before this epoch (overrides --raw-days)")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not args.sqlite.exists():
        print(f"no database at {args.sqlite}", file=sys.stderr)
        return 1

    rules = dataclasses.replace(DEFAULT_RULES, keep_above_p95=args.p95)
    stamp = lambda: dt.datetime.now().astimezone().isoformat(timespec="seconds")  # noqa: E731
    conn = open_db(args.sqlite)
    began = time.time()
    try:
        stats = compact(
            conn,
            raw_days=args.raw_days,
            rules=rules,
            dry_run=args.dry_run,
            max_hours=args.max_hours,
            until_epoch=args.until_epoch,
            log=lambda message: print(f"{stamp()} {message}", flush=True),
        )
    except CompactionError as exc:
        print(f"{stamp()} ERROR {exc}", file=sys.stderr, flush=True)
        return 2
    print(f"{stamp()} compact {stats.summary()} elapsed_s={time.time() - began:.1f}", flush=True)

    if args.vacuum and not args.dry_run:
        began = time.time()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        print(f"{stamp()} vacuum done elapsed_s={time.time() - began:.1f} size_bytes={args.sqlite.stat().st_size}", flush=True)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
