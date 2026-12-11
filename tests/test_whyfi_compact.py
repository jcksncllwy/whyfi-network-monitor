"""Tests for scripts/whyfi_compact.py. Run: python3 -m unittest discover -s tests"""

from __future__ import annotations

import dataclasses
import datetime as dt
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import whyfi_compact as wc  # noqa: E402
import whyfi_store  # noqa: E402


TZ = dt.timezone(dt.timedelta(hours=-8))
# A fixed "now" whose 14-day cutoff falls on a clean hour boundary.
NOW = dt.datetime(2026, 12, 1, 12, 30, tzinfo=TZ).timestamp()
OLD_HOUR = dt.datetime(2026, 11, 10, 9, 0, tzinfo=TZ)  # well past the 14-day window
RECENT = dt.datetime(2026, 11, 30, 9, 0, tzinfo=TZ)  # inside the window


def stamp(base: dt.datetime, seconds: float) -> str:
    return (base + dt.timedelta(seconds=seconds)).isoformat()


class CompactTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "whyfi.sqlite"
        whyfi_store.connect(self.path).close()  # create the real schema
        self.conn = wc.open_db(self.path)
        self.cycle = 0

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def add(self, when: str, probe: str, target: str, ok: bool = True, latency: float | None = None,
            detail: str = "", network_id: int | None = 1) -> int:
        self.cycle += 1
        whyfi_store.insert_row(
            self.conn,
            {"timestamp": when, "cycle": self.cycle, "probe": probe, "target": target,
             "ok": ok, "latency_ms": latency, "detail": detail},
            network_id,
        )
        return int(self.conn.execute("SELECT MAX(id) FROM samples").fetchone()[0])

    def add_pings(self, base: dt.datetime, latencies: list[float], target: str = "1.1.1.1") -> list[int]:
        return [self.add(stamp(base, i * 15), "ping", target, latency=value, detail="ok")
                for i, value in enumerate(latencies)]

    def surviving(self) -> set[int]:
        return {row[0] for row in self.conn.execute("SELECT id FROM samples")}

    def reasons(self, sample_id: int) -> set[str]:
        row = self.conn.execute("SELECT reasons FROM sample_anomalies WHERE sample_id = ?", (sample_id,)).fetchone()
        return set(row[0].split(",")) if row else set()

    def compact(self, **kwargs) -> wc.CompactionStats:
        return wc.compact(self.conn, now=NOW, **kwargs)


class RollupTests(CompactTestCase):
    def test_rolls_up_old_hour_and_deletes_normal_rows(self) -> None:
        ids = self.add_pings(OLD_HOUR, [10.0, 20.0, 30.0, 40.0])
        stats = self.compact()

        self.assertEqual(self.surviving(), set())
        self.assertEqual(stats.samples_read, 4)
        self.assertEqual(stats.samples_deleted, 4)
        rollup = self.conn.execute("SELECT * FROM sample_rollups_hourly").fetchone()
        self.assertEqual(rollup["hour_epoch"], int(OLD_HOUR.timestamp()))
        self.assertEqual((rollup["probe"], rollup["target"], rollup["network_id"]), ("ping", "1.1.1.1", 1))
        self.assertEqual(rollup["sample_count"], 4)
        self.assertEqual(rollup["ok_count"], 4)
        self.assertEqual(rollup["failure_count"], 0)
        self.assertEqual(rollup["latency_min"], 10.0)
        self.assertEqual(rollup["latency_max"], 40.0)
        self.assertAlmostEqual(rollup["latency_avg"], 25.0)
        self.assertAlmostEqual(rollup["latency_p50"], 25.0)
        self.assertAlmostEqual(rollup["latency_p95"], 38.5)
        self.assertFalse(any(self.reasons(i) for i in ids))

    def test_details_of_deleted_rows_are_removed(self) -> None:
        self.add(stamp(OLD_HOUR, 0), "ping_burst", "1.1.1.1", latency=15.0,
                 detail="transmitted=8,received=8,loss_pct=0.0,jitter_ms=1.1")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sample_details").fetchone()[0], 4)
        self.compact()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sample_details").fetchone()[0], 0)

    def test_recent_rows_are_untouched(self) -> None:
        recent = self.add_pings(RECENT, [10.0, 900.0])
        self.add(stamp(RECENT, 60), "ping", "8.8.8.8", ok=False, detail="timeout")
        stats = self.compact()
        self.assertEqual(stats.samples_read, 0)
        self.assertTrue(set(recent) <= self.surviving())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sample_rollups_hourly").fetchone()[0], 0)

    def test_rollups_split_by_network(self) -> None:
        self.add(stamp(OLD_HOUR, 0), "ping", "1.1.1.1", latency=10.0, network_id=1)
        self.add(stamp(OLD_HOUR, 15), "ping", "1.1.1.1", latency=12.0, network_id=2)
        self.add(stamp(OLD_HOUR, 30), "ping", "1.1.1.1", latency=14.0, network_id=None)
        self.compact()
        rows = self.conn.execute(
            "SELECT network_id, sample_count FROM sample_rollups_hourly ORDER BY IFNULL(network_id, 0)"
        ).fetchall()
        self.assertEqual([tuple(r) for r in rows], [(None, 1), (1, 1), (2, 1)])

    def test_rerun_is_idempotent_and_does_not_double_count(self) -> None:
        self.add_pings(OLD_HOUR, [10.0, 20.0])
        failed = self.add(stamp(OLD_HOUR, 60), "ping", "1.1.1.1", ok=False, detail="timeout")
        self.compact()
        before = [tuple(r) for r in self.conn.execute("SELECT hour_epoch, sample_count, failure_count FROM sample_rollups_hourly")]
        stats = self.compact()
        after = [tuple(r) for r in self.conn.execute("SELECT hour_epoch, sample_count, failure_count FROM sample_rollups_hourly")]
        self.assertEqual(stats.samples_read, 0)
        self.assertEqual(before, after)
        self.assertEqual(self.surviving(), {failed})

    def test_later_run_picks_up_newly_aged_hours(self) -> None:
        self.add_pings(OLD_HOUR, [10.0])
        self.add_pings(RECENT, [10.0])
        self.compact()
        self.assertEqual(len(self.surviving()), 1)
        stats = wc.compact(self.conn, now=NOW + 15 * 86400)
        self.assertEqual(stats.samples_read, 1)
        self.assertEqual(self.surviving(), set())

    def test_dry_run_changes_nothing(self) -> None:
        ids = self.add_pings(OLD_HOUR, [10.0, 20.0])
        stats = self.compact(dry_run=True)
        self.assertEqual(stats.samples_deleted, 2)
        self.assertEqual(self.surviving(), set(ids))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sample_rollups_hourly").fetchone()[0], 0)
        self.assertIsNone(self.conn.execute("SELECT value FROM metadata WHERE key = ?", (wc.WATERMARK_KEY,)).fetchone())

    def test_conflicting_rollup_rolls_back_hour(self) -> None:
        ids = self.add_pings(OLD_HOUR, [10.0, 20.0])
        wc.ensure_schema(self.conn)
        self.conn.execute(
            "INSERT INTO sample_rollups_hourly(hour_epoch, hour_start, network_id, probe, target, sample_count,"
            " ok_count, failure_count, anomaly_count, latency_count) VALUES (?, '', 1, 'ping', '1.1.1.1', 1, 1, 0, 0, 0)",
            (int(OLD_HOUR.timestamp()),),
        )
        with self.assertRaises(wc.CompactionError):
            self.compact()
        self.assertEqual(self.surviving(), set(ids))
        self.assertFalse(self.conn.in_transaction)

    def test_multiple_hours_and_gaps(self) -> None:
        self.add_pings(OLD_HOUR, [10.0])
        self.add_pings(OLD_HOUR + dt.timedelta(days=3, hours=5), [11.0])
        stats = self.compact()
        self.assertEqual(stats.hours_processed, 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sample_rollups_hourly").fetchone()[0], 2)


class AnomalyTests(CompactTestCase):
    def test_failures_are_kept_with_details(self) -> None:
        failed = self.add(stamp(OLD_HOUR, 0), "http_timing", "https://x/", ok=False,
                          detail="http_code=000,error=timeout")
        self.compact()
        self.assertEqual(self.surviving(), {failed})
        self.assertIn("failure", self.reasons(failed))
        self.assertGreater(self.conn.execute(
            "SELECT COUNT(*) FROM sample_details WHERE sample_id = ?", (failed,)).fetchone()[0], 0)
        rollup = self.conn.execute("SELECT failure_count, anomaly_count FROM sample_rollups_hourly").fetchone()
        self.assertEqual(tuple(rollup), (1, 1))

    def test_latency_threshold(self) -> None:
        normal, slow = self.add_pings(OLD_HOUR, [12.0, 400.0])
        self.compact()
        self.assertEqual(self.surviving(), {slow})
        self.assertIn("latency_threshold", self.reasons(slow))

    def test_threshold_prefix_match(self) -> None:
        rules = wc.DEFAULT_RULES
        self.assertEqual(rules.latency_threshold_for("http_timing4"), rules.latency_threshold_ms["http"])
        self.assertEqual(rules.latency_threshold_for("dns_matrix"), rules.latency_threshold_ms["dns"])
        self.assertEqual(rules.latency_threshold_for("ping_burst"), rules.latency_threshold_ms["ping_burst"])
        self.assertEqual(rules.latency_threshold_for("mystery"), rules.default_latency_threshold_ms)

    def test_median_spike_is_kept(self) -> None:
        # p50 = 12; bar = max(3 * 12, 12 + 50) = 62. 100 ms is a spike under the 150 ms threshold.
        latencies = [10.0 + (i % 5) for i in range(39)] + [100.0]
        ids = self.add_pings(OLD_HOUR, latencies)
        self.compact()
        self.assertEqual(self.surviving(), {ids[-1]})
        self.assertEqual(self.reasons(ids[-1]), {"latency_spike"})

    def test_quiet_hour_tail_is_not_kept_by_default(self) -> None:
        # The old p95 rule kept 60 here (above p95 = 14). It isn't an anomaly: 60 < 62.
        latencies = [10.0 + (i % 5) for i in range(39)] + [60.0]
        self.add_pings(OLD_HOUR, latencies)
        self.compact()
        self.assertEqual(self.surviving(), set())

    def test_spikes_over_five_percent_are_all_kept(self) -> None:
        # 4 of 34 rows (12%) spike. They inflate p95 but not the median.
        latencies = [12.0] * 30 + [100.0, 110.0, 120.0, 130.0]
        ids = self.add_pings(OLD_HOUR, latencies)
        self.compact()
        self.assertEqual(self.surviving(), set(ids[-4:]))
        p95_only = dataclasses.replace(wc.DEFAULT_RULES, keep_latency_spikes=False, keep_above_p95=True)
        row = {"probe": "ping", "target": "t", "ok": 1, "latency_ms": 100.0, "detail": "", "network_id": 1}
        context = wc.SampleContext(bucket_p95=wc.percentile(sorted(latencies), 0.95))
        self.assertEqual(wc.anomaly_reasons(row, context, p95_only), [])  # what the p95 rule would have missed

    def test_whole_bad_hour_is_kept_by_absolute_threshold(self) -> None:
        ids = self.add_pings(OLD_HOUR, [200.0 + (i % 3) for i in range(30)])
        self.compact()
        self.assertEqual(self.surviving(), set(ids))
        self.assertTrue(all(self.reasons(i) == {"latency_threshold"} for i in ids))

    def test_spike_rule_needs_min_samples(self) -> None:
        self.add_pings(OLD_HOUR, [10.0, 11.0, 100.0])  # under 20 samples: only the 150 ms threshold applies
        self.compact()
        self.assertEqual(self.surviving(), set())

    def test_p95_rule_is_opt_in(self) -> None:
        latencies = [10.0 + (i % 5) for i in range(39)] + [60.0]
        ids = self.add_pings(OLD_HOUR, latencies)
        self.compact(rules=dataclasses.replace(wc.DEFAULT_RULES, keep_above_p95=True))
        self.assertEqual(self.surviving(), {ids[-1]})
        self.assertEqual(self.reasons(ids[-1]), {"latency_above_p95"})

    def test_until_epoch_limits_region(self) -> None:
        first = self.add_pings(OLD_HOUR, [10.0])
        second = self.add_pings(OLD_HOUR + dt.timedelta(hours=2), [10.0])
        stats = self.compact(until_epoch=OLD_HOUR.timestamp() + 3600)
        self.assertEqual(stats.samples_read, 1)
        self.assertEqual(self.surviving(), set(second))
        self.assertNotIn(first[0], self.surviving())

    def test_packet_loss(self) -> None:
        clean = self.add(stamp(OLD_HOUR, 0), "ping_burst", "1.1.1.1", latency=15.0, detail="loss_pct=0.0")
        lossy = self.add(stamp(OLD_HOUR, 9), "ping_burst", "1.1.1.1", latency=15.0, detail="loss_pct=12.5")
        self.compact()
        self.assertEqual(self.surviving(), {lossy})
        self.assertIn("packet_loss", self.reasons(lossy))

    def test_http_error_status_even_when_ok(self) -> None:
        bad = self.add(stamp(OLD_HOUR, 0), "http_timing", "https://x/", latency=80.0, detail="http_code=503,total_ms=80")
        self.add(stamp(OLD_HOUR, 4), "http_timing", "https://x/", latency=80.0, detail="http_code=200,total_ms=80")
        self.compact()
        self.assertEqual(self.surviving(), {bad})
        self.assertIn("http_status", self.reasons(bad))

    def test_error_words_in_ok_detail_but_not_error_counters(self) -> None:
        odd = self.add(stamp(OLD_HOUR, 0), "dns", "example.com", latency=20.0, detail="SERVFAIL from upstream")
        self.add(stamp(OLD_HOUR, 15), "usage", "interface:en0", detail="rx_errors=0,tx_errors=0,rx_error_delta=0,tx_error_delta=0")
        errs = self.add(stamp(OLD_HOUR, 30), "usage", "interface:en0", detail="rx_errors=3,rx_error_delta=3,tx_error_delta=0")
        self.compact()
        self.assertEqual(self.surviving(), {odd, errs})
        self.assertEqual(self.reasons(odd), {"error_detail"})
        self.assertEqual(self.reasons(errs), {"interface_errors"})

    def test_wifi_roam_is_kept_but_rssi_wobble_is_not(self) -> None:
        detail = "interface=en0,bssid={b},rssi={r}dBm,noise=-91dBm,channel=48,phy=6"
        first = self.add(stamp(OLD_HOUR, 0), "state", "wifi_association", detail=detail.format(b="aa", r=-60))
        self.add(stamp(OLD_HOUR, 7), "state", "wifi_association", detail=detail.format(b="aa", r=-63))
        roam = self.add(stamp(OLD_HOUR, 14), "state", "wifi_association", detail=detail.format(b="bb", r=-63))
        self.add(stamp(OLD_HOUR, 21), "state", "wifi_association", detail=detail.format(b="bb", r=-61))
        weak = self.add(stamp(OLD_HOUR, 28), "state", "wifi_association", detail=detail.format(b="bb", r=-85))
        self.compact()
        self.assertEqual(self.surviving(), {roam, weak})
        self.assertNotIn(first, self.surviving())  # nothing before it to compare with
        self.assertEqual(self.reasons(roam), {"state_change"})
        self.assertEqual(self.reasons(weak), {"weak_signal"})

    def test_state_change_detected_across_runs(self) -> None:
        self.add(stamp(OLD_HOUR, 0), "state", "dns_servers", detail="1.1.1.1,1.0.0.1")
        self.add(stamp(OLD_HOUR, 7), "state", "dns_servers", detail="1.1.1.1,1.0.0.1")
        self.compact()
        self.assertEqual(self.surviving(), set())

        later = dt.datetime(2026, 11, 20, 9, 0, tzinfo=TZ)  # after the first run's cutoff
        same = self.add(stamp(later, 0), "state", "dns_servers", detail="1.1.1.1,1.0.0.1")
        changed = self.add(stamp(later, 7), "state", "dns_servers", detail="192.168.4.1")
        wc.compact(self.conn, now=NOW + 10 * 86400)
        self.assertEqual(self.surviving(), {changed})
        self.assertNotIn(same, self.surviving())

    def test_network_change_is_kept(self) -> None:
        self.add(stamp(OLD_HOUR, 0), "ping", "1.1.1.1", latency=10.0, network_id=1)
        moved = self.add(stamp(OLD_HOUR, 15), "ping", "1.1.1.1", latency=10.0, network_id=2)
        self.add(stamp(OLD_HOUR, 30), "ping", "1.1.1.1", latency=10.0, network_id=2)
        self.add(stamp(OLD_HOUR, 45), "ping", "1.1.1.1", latency=10.0, network_id=None)
        self.compact()
        self.assertEqual(self.surviving(), {moved})
        self.assertEqual(self.reasons(moved), {"network_change"})

    def test_monitor_gap_and_manual_events(self) -> None:
        gap = self.add(stamp(OLD_HOUR, 0), "monitor", "loop_timing", detail="cycle_start_gap_over_interval_s=600.0")
        self.add(stamp(OLD_HOUR, 15), "monitor", "loop_timing", detail="cycle_start_gap_over_interval_s=1.0")
        note = self.add(stamp(OLD_HOUR, 30), "manual_event", "note", detail="video stutter")
        self.compact()
        self.assertEqual(self.surviving(), {gap, note})
        self.assertEqual(self.reasons(gap), {"monitor_gap"})
        self.assertEqual(self.reasons(note), {"always_keep"})

    def test_anomaly_reasons_is_pure_and_configurable(self) -> None:
        row = {"probe": "ping", "target": "1.1.1.1", "ok": 1, "latency_ms": 200.0, "detail": "ok", "network_id": 1}
        self.assertEqual(wc.anomaly_reasons(row, wc.SampleContext()), ["latency_threshold"])
        relaxed = dataclasses.replace(wc.DEFAULT_RULES, latency_threshold_ms={"ping": 500.0})
        self.assertEqual(wc.anomaly_reasons(row, wc.SampleContext(), relaxed), [])


class ReaderTests(CompactTestCase):
    def test_rows_for_window_is_clamped_to_watermark(self) -> None:
        self.add_pings(OLD_HOUR, [10.0] * 3)
        kept = self.add(stamp(OLD_HOUR, 60), "ping", "1.1.1.1", ok=False, detail="timeout")
        recent = self.add_pings(RECENT, [11.0, 12.0])
        self.compact()
        self.assertIn(kept, self.surviving())  # the anomaly survives in samples...
        rows = whyfi_store.rows_for_window(self.conn, hours=24 * 60)
        self.assertEqual(len(rows), len(recent))  # ...but raw readers don't see it
        self.assertTrue(all(r["timestamp"].startswith("2026-11-30") for r in rows))

    def test_rows_for_window_unchanged_without_compaction(self) -> None:
        self.add_pings(OLD_HOUR, [10.0])
        self.add_pings(RECENT, [11.0])
        self.assertEqual(len(whyfi_store.rows_for_window(self.conn, hours=24 * 60)), 2)
        self.assertEqual(whyfi_store.rollups_for_window(self.conn, 24 * 60), [])

    def test_rollups_for_window(self) -> None:
        self.add_pings(OLD_HOUR, [10.0, 20.0])
        self.add_pings(OLD_HOUR + dt.timedelta(days=2), [30.0])
        self.add_pings(RECENT, [11.0])
        self.compact()
        all_rollups = whyfi_store.rollups_for_window(self.conn, None)
        self.assertEqual([r["sample_count"] for r in all_rollups], [2, 1])
        latest = RECENT.timestamp()
        hours = (latest - (OLD_HOUR + dt.timedelta(days=1)).timestamp()) / 3600
        recent_rollups = whyfi_store.rollups_for_window(self.conn, hours)
        self.assertEqual([r["sample_count"] for r in recent_rollups], [1])
        self.assertEqual(whyfi_store.rollups_for_window(self.conn, None, network_id=99), [])

    def test_summarize_rollups(self) -> None:
        import summarize_whyfi
        self.add_pings(OLD_HOUR, [10.0, 20.0])
        self.add(stamp(OLD_HOUR, 60), "ping", "1.1.1.1", ok=False, detail="timeout")
        self.add_pings(OLD_HOUR + dt.timedelta(hours=1), [40.0])
        self.add_pings(RECENT, [11.0])
        self.compact()
        rollups = whyfi_store.rollups_for_window(self.conn, None)
        item = summarize_whyfi.summarize_rollups(rollups)[("ping", "1.1.1.1")]
        self.assertEqual((item["hours"], item["samples"], item["failures"], item["anomalies"]), (2, 4, 1, 1))
        self.assertAlmostEqual(item["avg"], (10 + 20 + 40) / 3)
        self.assertEqual(item["max"], 40.0)
        raw = summarize_whyfi.read_rows(self.conn, None)
        self.assertEqual(len(raw), 1)  # clamped: the kept failure isn't mixed into raw stats


class RederiveTests(CompactTestCase):
    def test_rederive_restores_spikes_and_drops_p95_only_rows(self) -> None:
        import shutil
        import whyfi_rederive
        # Hour 1: spikes over 5% of the bucket. p95 kept only 120/130; the spike rule keeps all four.
        spikes = self.add_pings(OLD_HOUR, [12.0] * 30 + [100.0, 110.0, 120.0, 130.0])
        # Hour 2: quiet-hour tail. p95 kept 60; the spike rule doesn't.
        quiet = self.add_pings(OLD_HOUR + dt.timedelta(hours=1), [10.0 + (i % 5) for i in range(39)] + [60.0])
        failed = self.add(stamp(OLD_HOUR, 900), "ping", "8.8.8.8", ok=False, detail="timeout")
        self.add_pings(RECENT, [11.0])
        self.conn.close()
        backup = Path(self.tmp.name) / "backup.sqlite"
        shutil.copy(self.path, backup)
        self.conn = wc.open_db(self.path)

        old_rules = dataclasses.replace(wc.DEFAULT_RULES, keep_latency_spikes=False, keep_above_p95=True)
        self.compact(rules=old_rules)
        self.assertEqual(self.surviving() & set(spikes + quiet + [failed]), {spikes[-2], spikes[-1], quiet[-1], failed})
        watermark = float(self.conn.execute(
            "SELECT value FROM metadata WHERE key = ?", (wc.WATERMARK_KEY,)).fetchone()[0])

        derived = wc.open_db(backup)
        wc.compact(derived, until_epoch=watermark)
        derived.close()

        dry = whyfi_rederive.rederive(self.conn, backup, dry_run=True)
        self.assertEqual((dry["restored"], dry["dropped"]), (2, 1))
        self.assertIn(quiet[-1], self.surviving())  # dry run changed nothing

        stats = whyfi_rederive.rederive(self.conn, backup)
        self.assertEqual((stats["restored"], stats["dropped"]), (2, 1))
        self.assertEqual(self.surviving() & set(spikes + quiet + [failed]), set(spikes[-4:]) | {failed})
        self.assertEqual(self.reasons(spikes[-4]), {"latency_spike"})
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM sample_details WHERE sample_id = ?", (spikes[-4],)).fetchone()[0], 0)  # "ok" has no k=v
        self.assertEqual(self.reasons(quiet[-1]), set())
        counts = dict(self.conn.execute(
            "SELECT hour_epoch, anomaly_count FROM sample_rollups_hourly WHERE probe='ping' AND target='1.1.1.1'").fetchall())
        self.assertEqual(counts[int(OLD_HOUR.timestamp())], 4)
        self.assertEqual(counts[int(OLD_HOUR.timestamp()) + 3600], 0)

    def test_rederive_refuses_when_rollup_stats_differ(self) -> None:
        import shutil
        import whyfi_rederive
        self.add_pings(OLD_HOUR, [10.0, 20.0])
        self.conn.close()
        backup = Path(self.tmp.name) / "backup.sqlite"
        shutil.copy(self.path, backup)
        self.conn = wc.open_db(self.path)
        self.compact()
        watermark = float(self.conn.execute("SELECT value FROM metadata WHERE key = ?", (wc.WATERMARK_KEY,)).fetchone()[0])
        derived = wc.open_db(backup)
        derived.execute("INSERT INTO samples(timestamp, timestamp_epoch, cycle, probe, target, ok, latency_ms, detail)"
                        " VALUES (?, ?, 999, 'ping', '1.1.1.1', 1, 15.0, 'extra')",
                        (stamp(OLD_HOUR, 30), OLD_HOUR.timestamp() + 30))
        wc.compact(derived, until_epoch=watermark)
        derived.close()
        before = self.surviving()
        with self.assertRaises(whyfi_rederive.RederiveError):
            whyfi_rederive.rederive(self.conn, backup)
        self.assertEqual(self.surviving(), before)


class CliTests(CompactTestCase):
    def test_main_runs_and_vacuums(self) -> None:
        # Real "now" is used by the CLI, so use data far in the past.
        base = dt.datetime(2025, 1, 1, 9, tzinfo=TZ)
        self.add_pings(base, [10.0, 999.0])
        self.conn.close()
        self.assertEqual(wc.main(["--sqlite", str(self.path), "--vacuum"]), 0)
        self.conn = wc.open_db(self.path)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
