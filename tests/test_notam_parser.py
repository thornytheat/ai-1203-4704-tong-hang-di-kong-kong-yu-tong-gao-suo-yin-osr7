"""Unit tests for M1 notam_parser (TRAP-11, TRAP-23)."""

from __future__ import annotations

import unittest

from airline_notam_index.notam_parser import (
    assign_time_bucket,
    parse_notam_batch,
    parse_single_notam,
    parse_utc_timestamp_seconds,
)


class TestNotamParser(unittest.TestCase):
    def test_trap11_mixed_z_and_plus08_unify_to_same_utc_and_bucket(self) -> None:
        """TRAP-11: Timestamps in Z and +08:00 representing same instant share UTC seconds and time bucket."""
        s_utc, iso_utc = parse_utc_timestamp_seconds("2026-12-03T04:00:00Z")
        s_bj, iso_bj = parse_utc_timestamp_seconds("2026-12-03T12:00:00+08:00")
        s_ny, iso_ny = parse_utc_timestamp_seconds("2026-12-02T23:00:00-05:00")

        self.assertEqual(s_utc, s_bj)
        self.assertEqual(s_utc, s_ny)
        self.assertEqual(iso_utc, "2026-12-03T04:00:00Z")
        self.assertEqual(iso_bj, iso_utc)
        self.assertEqual(iso_ny, iso_utc)
        self.assertEqual(assign_time_bucket(s_utc, 15), assign_time_bucket(s_bj, 15))

    def test_trap23_half_open_window_boundary_assignment(self) -> None:
        """TRAP-23: Half-open [start, end) contains start but excludes end so adjacent bulletins do not double-count."""
        first, bad1 = parse_single_notam(
            {
                "notam_id": "A2026-WIN1",
                "action": "UPSERT",
                "grid_cells": ["G31N-121E-L01"],
                "lower_m": 0,
                "upper_m": 500,
                "effective_at": "2026-12-03T08:00:00+08:00",
                "expiry_at": "2026-12-03T12:00:00+08:00",
                "restriction_type": "RESTRICTED",
                "summary": "早班限飞时段",
            }
        )
        second, bad2 = parse_single_notam(
            {
                "notam_id": "A2026-WIN2",
                "action": "UPSERT",
                "grid_cells": ["G31N-121E-L01"],
                "lower_m": 0,
                "upper_m": 500,
                "effective_at": "2026-12-03T04:00:00Z",
                "expiry_at": "2026-12-03T08:00:00Z",
                "restriction_type": "RESTRICTED",
                "summary": "午班限飞时段",
            }
        )
        self.assertIsNone(bad1)
        self.assertIsNone(bad2)
        assert first is not None and second is not None
        boundary_s, _ = parse_utc_timestamp_seconds("2026-12-03T04:00:00Z")
        self.assertFalse(first.window.contains_instant(boundary_s))
        self.assertTrue(second.window.contains_instant(boundary_s))

    def test_truncated_and_inverted_records_quarantined_without_dropping_valid(self) -> None:
        """Corrupted records with missing expiry, empty grids, or inverted window go to quarantine."""
        batch = parse_notam_batch(
            {
                "batch_code": "BATCH-MIX",
                "issuer": "atc",
                "records": [
                    {
                        "notam_id": "A2026-GOOD1",
                        "action": "UPSERT",
                        "grid_cells": ["G31N-121E-L02"],
                        "lower_m": 100,
                        "upper_m": 800,
                        "effective_at": "2026-12-03T12:00:00+08:00",
                        "expiry_at": "2026-12-03T06:00:00Z",
                        "restriction_type": "RESTRICTED",
                        "summary": "跨时区有效通告",
                    },
                    {
                        "notam_id": "A2026-TRUNC",
                        "action": "UPSERT",
                        "grid_cells": [],
                        "lower_m": 100,
                        "upper_m": 600,
                        "effective_at": "2026-12-03T08:00:00+08:00",
                        "expiry_at": "",
                        "restriction_type": "RESTRICTED",
                        "summary": "截断缺字段",
                    },
                    {
                        "notam_id": "A2026-INVERT",
                        "action": "UPSERT",
                        "grid_cells": ["G31N-121E-L02"],
                        "lower_m": 600,
                        "upper_m": 200,
                        "effective_at": "2026-12-03T09:00:00Z",
                        "expiry_at": "2026-12-03T08:00:00Z",
                        "restriction_type": "PROHIBITED",
                        "summary": "倒挂时间高度",
                    },
                ],
            }
        )
        self.assertEqual(len(batch.valid_records), 1)
        self.assertEqual(len(batch.quarantined), 2)
        q_codes = [code for item in batch.quarantined for code in item.reason_codes]
        self.assertTrue(any("MISSING_GRID_CELLS" in c for c in q_codes))
        self.assertTrue(any("EMPTY_OR_INVERTED_WINDOW" in c for c in q_codes))

    def test_naive_timestamp_without_timezone_rejected(self) -> None:
        """Naive ISO timestamp without Z or explicit offset raises ValueError."""
        with self.assertRaises(ValueError):
            parse_utc_timestamp_seconds("2026-12-03T08:00:00")

    def test_invalid_grid_code_format_quarantined(self) -> None:
        """Malformed grid cell identifiers produce MALFORMED_GRID_CODE diagnostic."""
        parsed, bad = parse_single_notam(
            {
                "notam_id": "A2026-G001",
                "action": "UPSERT",
                "grid_cells": ["BAD-GRID-99"],
                "lower_m": 0,
                "upper_m": 400,
                "effective_at": "2026-12-03T01:00:00Z",
                "expiry_at": "2026-12-03T02:00:00Z",
                "restriction_type": "ADVISORY",
                "summary": "测试非法网格",
            }
        )
        self.assertIsNone(parsed)
        assert bad is not None
        self.assertTrue(any("MALFORMED_GRID_CODE" in c for c in bad.reason_codes))

    def test_summary_tokenization_includes_cjk_bigrams_and_grid_codes(self) -> None:
        """Parsed record tokens contain restriction type, grid codes, and CJK bi-grams."""
        parsed, bad = parse_single_notam(
            {
                "notam_id": "A2026-TOK1",
                "action": "UPSERT",
                "grid_cells": ["G31N-121E-L01"],
                "lower_m": 0,
                "upper_m": 600,
                "effective_at": "2026-12-03T01:00:00Z",
                "expiry_at": "2026-12-03T05:00:00Z",
                "restriction_type": "DRONE_SWARM",
                "summary": "无人机编队巡检",
            }
        )
        self.assertIsNone(bad)
        assert parsed is not None
        self.assertIn("drone_swarm", parsed.tokens)
        self.assertIn("g31n-121e-l01", parsed.tokens)
        self.assertIn("无人", parsed.tokens)
        self.assertIn("巡检", parsed.tokens)


if __name__ == "__main__":
    unittest.main()
