"""Offline regression tests: unusable Decision 1 answers must not become verdicts.

No network and no paid calls: DecisionFilter.call_decisions is mocked and the
stats/state files live in a TemporaryDirectory.
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import config as config_mod  # noqa: E402
import decision_filter as df  # noqa: E402
from store import Store  # noqa: E402
from test_decision_filter import fake_answers, topic  # noqa: E402

INVALID_RESPONSES = {
    "empty_dict": NS(answers={}),
    "none": NS(answers=None),
    "attr_missing": NS(),
    "empty_list": NS(answers=[]),
    "malformed_string": NS(answers="oops"),
    "malformed_int": NS(answers=42),
    "all_values_none": NS(answers={"valuable": None, "score": None, "category": None}),
    "unrelated_keys": NS(answers={"foo": 1}),
    "unusable_values": NS(answers={
        "valuable": {"noul": None},
        "score": {"score": "abc"},
        "category": {"choice": ""},
    }),
    "nan_values": NS(answers={"valuable": {"noul": float("nan")}, "score": {"score": float("nan")}}),
}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = Store(self.dir / "state.json", self.dir / "failures.jsonl")
        self.cfg = config_mod.load_config()
        self.cfg["_data_dir"] = str(self.dir)
        self.cfg["filter"] = {
            "enabled": True,
            "provider": "gemini_decision",
            "model": "gemini-decision-1",
            "prompt_version": "v1-decision1",
            "batch_size": 8,
            "body_chars": 1200,
            "attempts": 3,
            "backoff_s": [0, 0, 0],
            "timeout_s": 30,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def run_with(self, responses: dict):
        """responses: topic_id -> fake response (or exception). Returns (summary, calls)."""
        filt = df.DecisionFilter(self.cfg, self.store, lambda *_: None)
        calls = []
        order = [int(t["id"]) for t in self.store.pending()]

        def fake_create(api_key, topic_input, questions):
            tid = order[len(calls)]
            calls.append(tid)
            resp = responses[tid]
            if isinstance(resp, Exception):
                raise resp
            return resp

        with mock.patch.object(df, "resolve_gemini_api_key", return_value=("fake", "env:GEMINI_API_KEY")):
            with mock.patch.object(filt, "call_decisions", side_effect=fake_create):
                summary = filt.run()
        return summary, calls

    def stats_rows(self):
        path = self.dir / "decision_stats.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def failures(self):
        path = self.dir / "failures.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class InvalidAnswerTests(Base):
    def test_invalid_responses_not_persisted_and_counted_failed(self):
        for name, resp in INVALID_RESPONSES.items():
            with self.subTest(name=name):
                self.tearDown()
                self.setUp()
                try:
                    self.store.upsert_topics([topic(1)])
                    self.store.save()
                    summary, calls = self.run_with({1: resp})
                    t = self.store.get(1)
                    self.assertEqual(len(calls), 1, "no extra paid retry in the same call")
                    self.assertIsNone(t.get("filter"), "invalid response must not be persisted")
                    self.assertNotEqual(t.get("state"), "rejected")
                    self.assertTrue(self.store.needs_model_verdict(t), "must stay eligible")
                    self.assertIn(1, [int(x["id"]) for x in self.store.pending()])
                    self.assertEqual(summary["judged"], 0)
                    self.assertFalse(summary["ok"])
                    self.assertGreaterEqual(summary["batches_failed"], 1)
                    rows = self.stats_rows()
                    self.assertEqual(len(rows), 1)
                    self.assertFalse(rows[0]["ok"], "decision stats must record a failure")
                    self.assertIn("filter_batch", [f.get("stage") for f in self.failures()])
                finally:
                    self.tearDown()

    def test_invalid_topic_is_judged_on_later_cycle(self):
        self.store.upsert_topics([topic(1)])
        self.store.save()
        self.run_with({1: NS(answers={})})
        self.assertTrue(self.store.needs_model_verdict(self.store.get(1)))
        summary, calls = self.run_with({1: NS(answers=fake_answers(noul=0.9, score=8.0))})
        self.assertEqual(calls, [1])
        self.assertEqual(summary["judged"], 1)
        t = self.store.get(1)
        self.assertTrue(t["filter"]["valuable"])
        self.assertEqual(t["filter"]["score"], 80)
        self.assertFalse(self.store.needs_model_verdict(t))
        self.assertEqual([r["ok"] for r in self.stats_rows()], [False, True])

    def test_invalid_does_not_overwrite_stale_previous_verdict(self):
        # A topic judged earlier whose content changed is eligible again; an invalid
        # answer must leave the old verdict bytes alone.
        self.store.upsert_topics([topic(1)])
        self.store.save()
        self.run_with({1: NS(answers=fake_answers(noul=0.9, score=8.0))})
        self.store.set_fields(1, body_text="更新后的正文，内容变化")
        self.store.save()
        before = copy.deepcopy(self.store.get(1)["filter"])
        self.assertTrue(self.store.needs_model_verdict(self.store.get(1)))
        self.run_with({1: NS(answers={})})
        self.assertEqual(self.store.get(1)["filter"], before)
        self.assertTrue(self.store.needs_model_verdict(self.store.get(1)))


class PartialAndValidTests(Base):
    def test_partial_only_category_still_degrades(self):
        self.store.upsert_topics([topic(1)])
        self.store.save()
        summary, _ = self.run_with({1: NS(answers={"category": fake_answers()["category"]})})
        t = self.store.get(1)
        self.assertEqual(summary["judged"], 1)
        self.assertTrue(summary["ok"])
        self.assertEqual(
            (t["filter"]["valuable"], t["filter"]["score"], t["filter"]["category"]),
            (False, 0, "模型发布"),
        )
        self.assertEqual([r["ok"] for r in self.stats_rows()], [True])

    def test_partial_missing_noul_falls_back_to_score(self):
        self.store.upsert_topics([topic(1)])
        self.store.save()
        answers = {k: v for k, v in fake_answers(score=6.5).items() if k != "valuable"}
        summary, _ = self.run_with({1: NS(answers=answers)})
        t = self.store.get(1)
        self.assertEqual(summary["judged"], 1)
        self.assertEqual((t["filter"]["valuable"], t["filter"]["score"]), (True, 65))

    def test_partial_only_low_noul(self):
        self.store.upsert_topics([topic(1)])
        self.store.save()
        summary, _ = self.run_with({1: NS(answers={"valuable": {"noul": 0.1}})})
        self.assertEqual(summary["judged"], 1)
        self.assertFalse(self.store.get(1)["filter"]["valuable"])

    def test_valid_answers_still_persist(self):
        self.store.upsert_topics([topic(1), topic(2, title="纯水闲聊今天天气")])
        self.store.save()
        summary, calls = self.run_with({
            1: NS(answers=fake_answers(noul=0.92, score=8.1)),
            2: NS(answers=fake_answers(noul=0.2, score=1.5, choice="水文闲聊")),
        })
        self.assertEqual(len(calls), 2)
        self.assertTrue(summary["ok"], summary)
        self.assertEqual(summary["judged"], 2)
        self.assertEqual(summary["picked"], 1)
        self.assertEqual(self.store.get(1)["state"], "picked")
        self.assertEqual(self.store.get(2)["state"], "rejected")
        self.assertEqual([r["ok"] for r in self.stats_rows()], [True, True])

    def test_mixed_batch_valid_persisted_invalid_left_pending(self):
        self.store.upsert_topics([topic(1), topic(2)])
        self.store.save()
        summary, calls = self.run_with({1: NS(answers={}), 2: NS(answers=fake_answers())})
        self.assertEqual(sorted(calls), [1, 2])
        self.assertEqual(summary["judged"], 1)
        self.assertFalse(summary["ok"])
        self.assertIsNone(self.store.get(1).get("filter"))
        self.assertTrue(self.store.needs_model_verdict(self.store.get(1)))
        self.assertIsNotNone(self.store.get(2).get("filter"))
        self.assertEqual(sorted(r["ok"] for r in self.stats_rows()), [False, True])


class OwnerStateProtectionTests(Base):
    def seed_owner_state(self):
        self.store.upsert_topics([topic(1), topic(2), topic(3)])
        self.store.queue_add(1)  # 收藏
        self.store.queue_add(2)
        self.store.set_manual_override(2, "keep")  # 人工判定
        self.store.set_manual_override(3, "skip")
        self.store.save()

    def owner_snapshot(self):
        return {
            "queue": list(self.store.queue()),
            "overrides": {i: self.store.get(i).get("manual_override") for i in (1, 2, 3)},
            "states": {i: self.store.get(i).get("state") for i in (1, 2, 3)},
        }

    def test_invalid_response_keeps_favorites_and_manual_overrides(self):
        self.seed_owner_state()
        before = self.owner_snapshot()
        self.run_with({1: NS(answers={}), 2: NS(answers=None), 3: NS(answers="bad")})
        self.assertEqual(self.owner_snapshot(), before)
        for i in (1, 2, 3):
            self.assertIsNone(self.store.get(i).get("filter"))
            self.assertTrue(self.store.needs_model_verdict(self.store.get(i)))
        # persisted file agrees
        saved = json.loads((self.dir / "state.json").read_text())
        self.assertEqual(sorted(saved.get("queue") or []), [1, 2])

    def test_valid_response_keeps_favorites_and_manual_overrides(self):
        self.seed_owner_state()
        before = self.owner_snapshot()
        self.run_with({i: NS(answers=fake_answers(noul=0.1, score=1.0)) for i in (1, 2, 3)})
        after = self.owner_snapshot()
        self.assertEqual(after["queue"], before["queue"])
        self.assertEqual(after["overrides"], before["overrides"])
        # manual keep/skip still rule the display state
        self.assertEqual(after["states"][2], before["states"][2])
        self.assertEqual(after["states"][3], before["states"][3])

    def test_read_state_is_not_server_side(self):
        # Read state is browser-local (store.py header); the server verdict path
        # must not introduce or write any read field.
        self.store.upsert_topics([topic(1)])
        self.store.save()
        self.run_with({1: NS(answers={})})
        self.run_with({1: NS(answers=fake_answers())})
        saved = json.loads((self.dir / "state.json").read_text())
        blob = json.dumps(saved)
        self.assertNotIn('"read"', blob)
        self.assertNotIn("read_state", blob)


if __name__ == "__main__":
    unittest.main()
