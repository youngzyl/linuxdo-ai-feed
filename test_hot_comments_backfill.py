import copy
import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import config
from collector import Collector
from hot_comments_backfill import backfill_budget, select_backfill_candidates
from pipeline import Pipeline
from singleton import CycleLock
from store import Store


def topic(tid, state="picked", created="2026-11-01T00:00:00Z", replies=2, **extra):
    row = {
        "id": tid, "state": state, "created_at": created, "reply_count": replies,
        "detail_fetched": True, "detail_source": "rss", "title": f"t{tid}",
        "body_text": f"body {tid}", "source_version": f"v1:{tid}",
    }
    row.update(extra)
    return row


class SelectionTests(unittest.TestCase):
    def test_picked_newest_first_then_pending_newest_first(self):
        rows = [
            topic(1, "pending", "2026-12-08T00:00:00Z"),
            topic(2, "picked", "2026-11-01T00:00:00Z"),
            topic(3, "picked", "2026-11-05T00:00:00Z"),
            topic(4, "pending", "2026-12-01T00:00:00Z"),
            topic(5, "rejected", "2026-12-09T00:00:00Z"),
        ]
        self.assertEqual(select_backfill_candidates(rows, limit=10), [3, 2, 1, 4])
        self.assertEqual(select_backfill_candidates(rows, limit=3), [3, 2, 1])

    def test_skips_no_replies_existing_hot_comments_undetailed_and_exhausted(self):
        rows = [
            topic(1, replies=0),
            topic(2, hot_comments=[]),
            topic(3, hot_comments=[{"post_number": 2}]),
            topic(4, detail_fetched=False),
            topic(5, hot_comments_backfill={"attempts": 3, "status": "failed"}),
            topic(6, hot_comments_backfill={"attempts": 2, "status": "failed"}),
            topic(7),
        ]
        self.assertEqual(select_backfill_candidates(rows, limit=10), [7, 6])

    def test_budget_opt_in_and_shared_detail_budget(self):
        off = {"hot_comments_backfill_enabled": False, "hot_comments_backfill_max_per_cycle": 5}
        on = {"hot_comments_backfill_enabled": True, "hot_comments_backfill_max_per_cycle": 5}
        self.assertEqual(backfill_budget(off, detail_budget=15, detail_used=0), 0)
        self.assertEqual(backfill_budget({}, detail_budget=15, detail_used=0), 0)
        self.assertEqual(backfill_budget(on, detail_budget=15, detail_used=0), 5)
        self.assertEqual(backfill_budget(on, detail_budget=15, detail_used=12), 3)
        self.assertEqual(backfill_budget(on, detail_budget=15, detail_used=15), 0)
        self.assertEqual(backfill_budget(on, detail_budget=15, detail_used=20), 0)


def _detail(tid):
    return {
        "body_text": f"REFRESHED BODY {tid}",
        "hot_comments": [{"post_number": 3, "username": "u", "like_count": 4, "reply_count": 0,
                          "score": 1.0, "heat": 41, "excerpt": "hot"}],
        "media": [{"kind": "video", "url": "https://linux.do/uploads/a.mp4", "mime_hint": "video/mp4"}],
    }


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pth = pathlib.Path(self.tmp.name)
        self.store = Store(self.pth / "state.json", self.pth / "failures")
        self.cfg = config.load_config(self.pth / "missing-config.json")
        self.cfg["fetch"].update(rss_delay_s=0, detail_delay_s=0, jina_delay_s=0,
                                 challenge_wait_s=0, hot_comments_backfill_enabled=True)
        self.cfg["filter"]["enabled"] = False

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, rows):
        for row in rows:
            self.store.data["topics"][str(row["id"])] = copy.deepcopy(row)


class CollectorWriteTests(_Base):
    def test_writes_only_hot_comments_media_marker(self):
        self.add([topic(10), topic(11, "pending")])
        before = {k: copy.deepcopy(self.store.get(k)) for k in (10, 11)}
        c = Collector(self.cfg, self.store, lambda _: None)
        c.detail_direct = _detail
        with patch("collector.time.sleep"), patch("collector.http_util.cooldown_remaining", return_value=0):
            res = c.backfill_hot_comments([10, 11])
        self.assertEqual(res["hot_comments_backfill_ok"], 2)
        self.assertEqual(res["hot_comments_backfill_ids"], [10, 11])
        for tid in (10, 11):
            after = self.store.get(tid)
            self.assertEqual(len(after["hot_comments"]), 1)
            self.assertEqual(after["media"][0]["kind"], "video")
            self.assertEqual(after["hot_comments_backfill"]["status"], "ok")
            self.assertEqual(after["hot_comments_backfill"]["attempts"], 1)
            changed = {k for k in set(before[tid]) | set(after) if before[tid].get(k) != after.get(k)}
            self.assertEqual(changed, {"hot_comments", "media", "hot_comments_backfill"})
            self.assertTrue(after["detail_fetched"])
            self.assertEqual(after["body_text"], f"body {tid}")
            self.assertEqual(after["source_version"], f"v1:{tid}")

    def test_failure_marks_attempt_without_touching_other_fields(self):
        self.add([topic(20)])
        before = copy.deepcopy(self.store.get(20))
        c = Collector(self.cfg, self.store, lambda _: None)

        def boom(tid):
            raise RuntimeError("nope")

        c.detail_direct = boom
        c.detail_jina = boom
        with patch("collector.time.sleep"), patch("collector.http_util.cooldown_remaining", return_value=0):
            res = c.backfill_hot_comments([20])
        self.assertEqual(res["hot_comments_backfill_failed"], 1)
        after = self.store.get(20)
        self.assertNotIn("hot_comments", after)
        self.assertEqual(after["hot_comments_backfill"]["status"], "failed")
        self.assertEqual(after["hot_comments_backfill"]["attempts"], 1)
        self.assertTrue(after["detail_fetched"])
        for k in ("body_text", "source_version", "detail_source"):
            self.assertEqual(after[k], before[k])

    def test_jina_fallback_and_cooldown_defers(self):
        self.add([topic(30), topic(31)])
        c = Collector(self.cfg, self.store, lambda _: None)

        def boom(tid):
            raise RuntimeError("direct down")

        c.detail_direct = boom
        c.detail_jina = _detail
        with patch("collector.time.sleep"), patch("collector.http_util.cooldown_remaining", return_value=0):
            res = c.backfill_hot_comments([30])
        self.assertEqual(res["hot_comments_backfill_via_jina"], 1)
        self.assertEqual(self.store.get(30)["hot_comments_backfill"]["via"], "jina")
        with patch("collector.time.sleep"), patch("collector.http_util.cooldown_remaining", return_value=999):
            res = c.backfill_hot_comments([31])
        self.assertEqual(res["hot_comments_backfill_deferred"], 1)
        self.assertNotIn("hot_comments_backfill", self.store.get(31))


class PipelineTests(_Base):
    def _pipe(self):
        pipe = Pipeline(self.cfg, self.store, lambda _: None)
        pipe.cycle_lock = CycleLock(self.pth / "cycle")
        c = pipe.collector
        c.categories = {1: "x"}
        c.fetch_list = lambda pages=None: {"topics": [], "pages": 1, "page_errors": []}
        c.fetch_rss_bodies = lambda: {}
        return pipe

    def test_cycle_backfills_five_picked_newest_first_and_keeps_detail_fetched(self):
        rows = [topic(100 + i, "picked", f"2026-11-{10 + i:02d}T00:00:00Z") for i in range(7)]
        rows += [topic(200 + i, "pending", f"2026-12-{10 + i:02d}T00:00:00Z") for i in range(3)]
        self.add(rows)
        pipe = self._pipe()
        calls = []

        def direct(tid):
            calls.append(tid)
            return _detail(tid)

        pipe.collector.detail_direct = direct
        logs = []
        pipe.log = logs.append
        with patch("pipeline.time.sleep"), patch("collector.time.sleep"), \
                patch("collector.http_util.cooldown_remaining", return_value=0):
            pipe.run_cycle()
        self.assertEqual(calls, [106, 105, 104, 103, 102])
        self.assertTrue(all(self.store.get(t)["detail_fetched"] for t in calls))
        self.assertNotIn("hot_comments", self.store.get(101))
        self.assertTrue(any("hot_comments backfill: selected 5" in m for m in logs))

    def test_disabled_flag_does_nothing(self):
        self.cfg["fetch"]["hot_comments_backfill_enabled"] = False
        self.add([topic(300)])
        pipe = self._pipe()
        pipe.collector.detail_direct = lambda tid: self.fail("backfill must not fetch when disabled")
        with patch("pipeline.time.sleep"), patch("collector.time.sleep"):
            pipe.run_cycle()
        self.assertNotIn("hot_comments", self.store.get(300))

    def test_fresh_detail_work_consumes_shared_budget_first(self):
        self.cfg["fetch"]["detail_max_per_cycle"] = 6
        self.add([topic(400 + i, "picked", f"2026-11-{10 + i:02d}T00:00:00Z") for i in range(6)])
        fresh = [topic(500 + i, "pending", detail_fetched=False) for i in range(3)]
        self.add(fresh)
        pipe = self._pipe()
        calls = []

        def direct(tid):
            calls.append(tid)
            return _detail(tid)

        pipe.collector.detail_direct = direct
        with patch("pipeline.time.sleep"), patch("collector.time.sleep"), \
                patch("collector.http_util.cooldown_remaining", return_value=0):
            pipe.run_cycle()
        backfilled = [t for t in calls if 400 <= t < 406]
        self.assertEqual(len([t for t in calls if 500 <= t < 503]), 3)
        self.assertEqual(len(backfilled), 3)  # 6 - 3 fresh = 3 left, under the cap of 5


if __name__ == "__main__":
    unittest.main()
