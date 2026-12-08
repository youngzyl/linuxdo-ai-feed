"""Tests for hot-comment ranking, Decision input formatting, and API field names."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import hot_comments as hc  # noqa: E402
import decision_filter as df  # noqa: E402
import server as server_mod  # noqa: E402


def post(n, *, likes=0, replies=0, score=0, user="u", cooked="<p>hi</p>"):
    return {
        "post_number": n,
        "like_count": likes,
        "reply_count": replies,
        "score": score,
        "username": user,
        "cooked": cooked,
    }


class HotCommentRankingTests(unittest.TestCase):
    def test_heat_formula_and_excludes_op(self):
        posts = [
            post(1, likes=99, replies=99, score=99, cooked="<p>OP</p>"),
            post(2, likes=1, replies=0, score=0, user="a", cooked="<p>low</p>"),
            post(3, likes=5, replies=2, score=10, user="b", cooked="<p>mid</p>"),
            post(4, likes=10, replies=1, score=0, user="c", cooked="<p>high</p>"),
        ]
        # heat: #4=103, #3=5*10+2*3+10=66, #2=10
        rows = hc.select_hot_comments(posts, top_n=2)
        self.assertEqual([r["post_number"] for r in rows], [4, 3])
        self.assertEqual(rows[0]["heat"], 103)
        self.assertEqual(rows[0]["username"], "c")
        self.assertIn("high", rows[0]["excerpt"])
        self.assertNotIn(1, [r["post_number"] for r in rows])

    def test_field_names_stable(self):
        rows = hc.select_hot_comments([post(2, likes=3, cooked="<p>x</p>")])
        self.assertEqual(
            set(rows[0]),
            {"post_number", "username", "like_count", "reply_count", "score", "heat", "excerpt"},
        )

    def test_format_for_decision_input(self):
        comments = hc.select_hot_comments(
            [post(5, likes=8, replies=1, user="bob", cooked="<p>重要补充</p>")]
        )
        block = hc.format_hot_comments_for_input(comments)
        self.assertIn("高热评论", block)
        self.assertIn("@bob", block)
        self.assertIn("重要补充", block)
        self.assertIn("勿总结", block)

    def test_build_topic_input_includes_hot_comments(self):
        topic = {
            "title": "T",
            "tags": ["人工智能"],
            "category": "开发调优",
            "reply_count": 3,
            "views": 10,
            "like_count": 1,
            "created_at": "2026-12-01T00:00:00Z",
            "body_text": "正文内容",
            "hot_comments": [
                {
                    "post_number": 2,
                    "username": "x",
                    "like_count": 4,
                    "reply_count": 0,
                    "score": 1,
                    "heat": 41,
                    "excerpt": "热评摘录",
                }
            ],
        }
        text = df.build_topic_input(topic)
        self.assertIn("热评摘录", text)
        self.assertIn("高热评论", text)

    def test_topic_detail_exposes_hot_comments(self):
        detail = server_mod.topic_detail(
            {
                "id": 9,
                "title": "t",
                "url": "https://linux.do/t/topic/9",
                "body_text": "body",
                "hot_comments": [
                    {
                        "post_number": 2,
                        "username": "z",
                        "like_count": 1,
                        "reply_count": 0,
                        "score": 0,
                        "heat": 10,
                        "excerpt": "e",
                    }
                ],
            }
        )
        self.assertIn("hot_comments", detail)
        self.assertEqual(detail["hot_comments"][0]["post_number"], 2)


if __name__ == "__main__":
    unittest.main()
