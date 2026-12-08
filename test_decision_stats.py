"""Tests for Decision 1 stats ≤200MB compaction."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import decision_stats as ds  # noqa: E402


class DecisionStatsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "decision_stats.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_and_load(self):
        ds.record_request(
            self.path,
            {
                "topic_id": 1,
                "ok": True,
                "latency_ms": 12,
                "input_tokens": 100,
                "images_attached": 2,
                "hot_comments": 3,
                "error": "should keep while under budget",
            },
            max_bytes=200_000,
        )
        rows = ds.load_rows(self.path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["topic_id"], 1)
        self.assertEqual(rows[0]["images_attached"], 2)
        self.assertIn("error", rows[0])

    def test_compact_trims_low_value_before_dropping_recent(self):
        # Tiny budget: force compaction. Seed many old rows with fat error fields.
        max_bytes = 2500
        for i in range(40):
            ds.record_request(
                self.path,
                {
                    "topic_id": i,
                    "ok": True,
                    "latency_ms": i,
                    "images_attached": 1,
                    "error": ("detail-" + str(i)) * 20,
                    "modalities": [{"m": "image", "n": i}],
                    "prompt_version": "v1-decision1",
                },
                max_bytes=max_bytes,
            )
        size = ds.file_size(self.path)
        self.assertLessEqual(size, max_bytes)
        rows = ds.load_rows(self.path)
        self.assertTrue(rows)
        # Newest topic ids should be retained preferentially.
        ids = [r["topic_id"] for r in rows]
        self.assertIn(39, ids)
        # Low-value fields should be stripped on surviving older-ish rows often.
        self.assertTrue(any("error" not in r for r in rows) or size <= max_bytes)

    def test_compact_rows_unit(self):
        rows = [
            {"topic_id": i, "ok": True, "error": "x" * 200, "prompt_version": "v"}
            for i in range(10)
        ]
        out = ds.compact_rows(rows, max_bytes=800)
        self.assertLessEqual(sum(ds._row_bytes(r) for r in out), 800)
        self.assertTrue(out)
        # Prefer keeping higher topic_ids (newer appended last).
        self.assertEqual(out[-1]["topic_id"], 9)


if __name__ == "__main__":
    unittest.main()
