"""Tests for Decision 1 multimodal payload wiring (images first, soft-fail media)."""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import decision_filter as df  # noqa: E402
from multimodal_payload import build_decision_parts  # noqa: E402
from store import Store  # noqa: E402
import config as config_mod  # noqa: E402


class BuildDecisionPartsTests(unittest.TestCase):
    def test_images_first_and_soft_fail_video(self):
        topic = {
            "images": ["https://cdn.linux.do/a.jpg", "https://cdn.linux.do/b.jpg"],
            "images_omitted": 0,
            "media": [
                {"kind": "video", "url": "https://cdn.linux.do/x.mp4", "mime_hint": "video/mp4"}
            ],
        }

        def fetch_img(url):
            return b"JPEGDATA" + url.encode()

        def fetch_media(url):
            raise RuntimeError("video boom")

        built = build_decision_parts(
            topic, "hello text", fetch_img, media_fetcher=fetch_media
        )
        self.assertEqual(built["parts"][0]["type"], "text")
        self.assertEqual(built["images_attached"], 2)
        self.assertEqual(built["media_failed"], 1)
        self.assertIn("video", built["media_failed_kinds"])
        image_parts = [p for p in built["parts"] if p["type"] == "image"]
        self.assertEqual(len(image_parts), 2)
        # Image bytes survived the video failure.
        self.assertEqual(base64.b64decode(image_parts[0]["data"])[:8], b"JPEGDATA")

    def test_text_only_when_no_media(self):
        built = build_decision_parts({"images": []}, "only text", lambda u: b"x")
        self.assertEqual(built["parts"], [{"type": "text", "text": "only text"}])
        self.assertEqual(built["images_attached"], 0)


class DecisionFilterMultimodalTests(unittest.TestCase):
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
            "attempts": 1,
            "backoff_s": [0],
            "timeout_s": 30,
        }
        self.store.upsert_topics(
            [
                {
                    "id": 7,
                    "title": "带图发布",
                    "created_at": "2026-12-01T00:00:00Z",
                    "reply_count": 1,
                    "views": 10,
                    "like_count": 2,
                    "body_text": "见附图",
                    "detail_fetched": True,
                    "state": "pending",
                    "filter": None,
                    "images": ["https://cdn.linux.do/a.jpg"],
                    "images_omitted": 0,
                    "hot_comments": [
                        {
                            "post_number": 2,
                            "username": "u",
                            "like_count": 5,
                            "reply_count": 0,
                            "score": 0,
                            "heat": 50,
                            "excerpt": "热评",
                        }
                    ],
                }
            ]
        )
        self.store.save()

    def tearDown(self):
        self.tmp.cleanup()

    def test_judge_sends_image_parts(self):
        filt = df.DecisionFilter(self.cfg, self.store, lambda *_: None)
        captured = {}

        def fake_create(api_key, topic_input, questions):
            captured["input"] = topic_input
            return SimpleNamespace(
                answers={
                    "valuable": SimpleNamespace(type="noul", noul=0.9, confidence=0.9),
                    "score": SimpleNamespace(type="score", score=8.0, confidence=0.8),
                    "category": SimpleNamespace(
                        type="choice", choice="模型发布", confidence=0.7
                    ),
                },
                usage=SimpleNamespace(total_input_tokens=123, total_tokens=123),
            )

        with mock.patch.object(df, "resolve_gemini_api_key", return_value=("fake", "env")):
            with mock.patch.object(filt, "call_decisions", side_effect=fake_create):
                with mock.patch.object(filt, "_fetch_image", return_value=b"JPEGBYTES"):
                    verdict = filt.judge_topic(api_key="fake", topic=self.store.get(7))

        self.assertTrue(verdict["valuable"])
        self.assertIsInstance(captured["input"], list)
        types = [p["type"] for p in captured["input"]]
        self.assertEqual(types[0], "text")
        self.assertIn("image", types)
        self.assertIn("热评", captured["input"][0]["text"])
        self.assertEqual(verdict.get("decision_images_attached"), 1)
        stats_path = self.dir / "decision_stats.jsonl"
        self.assertTrue(stats_path.exists())
        line = stats_path.read_text(encoding="utf-8").strip().splitlines()[-1]
        row = json.loads(line)
        self.assertEqual(row["images_attached"], 1)
        self.assertEqual(row["hot_comments"], 1)
        self.assertTrue(row["ok"])


if __name__ == "__main__":
    unittest.main()
