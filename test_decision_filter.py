"""Unit tests for Gemini Decision 1 filter mapping and DecisionFilter.run."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import config as config_mod  # noqa: E402
import decision_filter as df  # noqa: E402
from pipeline import Pipeline, _build_filter  # noqa: E402
from store import Store  # noqa: E402


def topic(tid: int = 101, **extra) -> dict:
    record = {
        "id": tid,
        "title": "Gemini 3.0 Pro 正式发布并开放 API",
        "created_at": "2026-12-01T00:00:00Z",
        "reply_count": 12,
        "views": 900,
        "like_count": 40,
        "bumped_at": "2026-12-01T01:00:00Z",
        "category": "开发调优",
        "tags": ["人工智能"],
        "excerpt": "官方公告：新模型与价目",
        "body_text": "Google 发布 Gemini 3.0 Pro，开放 API，含价格与限额。",
        "detail_fetched": True,
        "state": "pending",
        "filter": None,
    }
    record.update(extra)
    return record


def fake_answers(*, noul=0.85, score=7.2, choice="模型发布", confidence=0.8):
    return {
        "valuable": SimpleNamespace(type="noul", noul=noul, confidence=confidence),
        "score": SimpleNamespace(
            type="score",
            score=score,
            confidence=confidence,
            probabilities={"7": 0.6, "8": 0.3, "6": 0.1},
            legend={"7": "x"},
        ),
        "category": SimpleNamespace(
            type="choice",
            choice=choice,
            confidence=confidence,
            probabilities={choice: confidence},
        ),
    }


class MappingTests(unittest.TestCase):
    def test_valuable_from_noul_threshold(self):
        v = df.map_answers_to_verdict(fake_answers(noul=0.60, score=4.0), topic())
        self.assertTrue(v["valuable"])
        self.assertEqual(v["score"], 40)
        v2 = df.map_answers_to_verdict(fake_answers(noul=0.59, score=9.0), topic())
        self.assertFalse(v2["valuable"])
        self.assertEqual(v2["score"], 90)

    def test_score_mapping_clamped(self):
        self.assertEqual(df.mapped_score_from_rubric(0), 0)
        self.assertEqual(df.mapped_score_from_rubric(10), 100)
        self.assertEqual(df.mapped_score_from_rubric(7.4), 74)
        self.assertEqual(df.mapped_score_from_rubric(-1), 0)
        self.assertEqual(df.mapped_score_from_rubric(99), 100)

    def test_category_and_templates(self):
        v = df.map_answers_to_verdict(fake_answers(choice="模型发布"), topic())
        self.assertEqual(v["category"], "模型发布")
        self.assertEqual(v["provider"], "gemini")
        self.assertEqual(v["model"], "gemini-decision-2")
        self.assertEqual(v["prompt_version"], "v1-decision1")
        self.assertIn("有价值", v["reason"])
        self.assertIn("模型发布", v["summary"])
        self.assertLessEqual(len(v["reason"]), df.TEXT_LIMITS["reason"])
        self.assertLessEqual(len(v["summary"]), df.TEXT_LIMITS["summary"])

    def test_unknown_category_becomes_other(self):
        v = df.map_answers_to_verdict(fake_answers(choice="不存在的类"), topic())
        self.assertEqual(v["category"], "其他")

    def test_missing_noul_falls_back_to_score_policy(self):
        answers = fake_answers(score=6.0)
        answers["valuable"] = SimpleNamespace(type="noul", noul=None, confidence=0.5)
        # noul None -> score 60 >= 60
        v = df.map_answers_to_verdict(answers, topic())
        self.assertTrue(v["valuable"])
        answers2 = fake_answers(score=5.9)
        answers2["valuable"] = SimpleNamespace(type="noul", noul=None, confidence=0.5)
        v2 = df.map_answers_to_verdict(answers2, topic())
        self.assertFalse(v2["valuable"])

    def test_dict_shaped_answers(self):
        answers = {
            "valuable": {"type": "noul", "noul": 0.91, "confidence": 0.91},
            "score": {"type": "score", "score": 8.0, "confidence": 0.7},
            "category": {"type": "choice", "choice": "安全事件", "confidence": 0.6},
        }
        v = df.map_answers_to_verdict(answers, topic())
        self.assertTrue(v["valuable"])
        self.assertEqual(v["score"], 80)
        self.assertEqual(v["category"], "安全事件")


class DecisionFilterRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = Store(self.dir / "state.json", self.dir / "failures.jsonl")
        self.store.upsert_topics([topic(1), topic(2, title="纯水闲聊今天天气")])
        self.store.save()
        self.cfg = config_mod.load_config()
        self.cfg["filter"] = {
            "enabled": True,
            "provider": "gemini_decision",
            "model": "gemini-decision-2",
            "prompt_version": "v1-decision1",
            "batch_size": 8,
            "body_chars": 1200,
            "attempts": 1,
            "backoff_s": [0],
            "timeout_s": 30,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_run_applies_verdicts_from_mocked_decisions(self):
        filt = df.DecisionFilter(self.cfg, self.store, lambda *_: None)
        calls = []

        def fake_create(api_key, topic_input, questions):
            calls.append((topic_input, set(questions)))
            # First pending is newest-first; return high noul for both
            title_line = topic_input.splitlines()[0]
            if "纯水" in title_line:
                ans = fake_answers(noul=0.2, score=1.5, choice="水文闲聊")
            else:
                ans = fake_answers(noul=0.92, score=8.1, choice="模型发布")
            return SimpleNamespace(answers=ans)

        with mock.patch.object(df, "resolve_gemini_api_key", return_value=("fake-key", "env:GEMINI_API_KEY")):
            with mock.patch.object(filt, "call_decisions", side_effect=fake_create):
                summary = filt.run()

        self.assertTrue(summary["ok"], summary)
        self.assertEqual(summary["judged"], 2)
        self.assertEqual(summary["picked"], 1)
        self.assertEqual(summary["provider"], "gemini")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], {"valuable", "score", "category"})

        t1 = self.store.get(1)
        t2 = self.store.get(2)
        # identify by title
        by_title = {self.store.get(i)["title"]: self.store.get(i) for i in (1, 2)}
        picked = by_title["Gemini 3.0 Pro 正式发布并开放 API"]
        rejected = by_title["纯水闲聊今天天气"]
        self.assertTrue(picked["filter"]["valuable"])
        self.assertEqual(picked["filter"]["provider"], "gemini")
        self.assertEqual(picked["filter"]["model"], "gemini-decision-2")
        self.assertEqual(picked["state"], "picked")
        self.assertFalse(rejected["filter"]["valuable"])
        self.assertEqual(rejected["state"], "rejected")

    def test_run_without_key_fails_when_pending(self):
        filt = df.DecisionFilter(self.cfg, self.store, lambda *_: None)
        with mock.patch.object(df, "resolve_gemini_api_key", return_value=(None, None)):
            summary = filt.run()
        self.assertFalse(summary["ok"])
        self.assertIn("GEMINI_API_KEY", summary["error"])

    def test_pipeline_selects_decision_filter(self):
        filt = _build_filter(self.cfg, self.store, lambda *_: None)
        self.assertIsInstance(filt, df.DecisionFilter)

    def test_pipeline_keeps_commandcode_by_default(self):
        cfg = config_mod.load_config()
        cfg["filter"]["provider"] = "commandcode"
        cfg["filter"]["model"] = "deepseek/deepseek-v4.1-flash"
        from filter import Filter

        filt = _build_filter(cfg, self.store, lambda *_: None)
        self.assertIsInstance(filt, Filter)

    def test_is_decision_filter_config(self):
        self.assertTrue(df.is_decision_filter_config({"filter": {"provider": "gemini_decision"}}))
        self.assertTrue(df.is_decision_filter_config({"filter": {"model": "gemini-decision-2"}}))
        self.assertTrue(df.is_decision_filter_config({"filter": {"model": "gemini-decision-1"}}))
        self.assertFalse(df.is_decision_filter_config({"filter": {"provider": "commandcode"}}))


class QuestionsShapeTests(unittest.TestCase):
    def test_build_questions_types(self):
        q = df.build_questions()
        self.assertEqual(q["valuable"]["type"], "noul")
        self.assertEqual(q["score"]["type"], "score")
        self.assertEqual(q["category"]["type"], "choice")
        self.assertEqual(len(q["score"]["criteria"]), 11)
        self.assertIn("模型发布", q["category"]["criteria"])
        self.assertIn("其他", q["category"]["criteria"])


if __name__ == "__main__":
    unittest.main()
