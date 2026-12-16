"""Gemini Decision 1 filter path for linux.do topic judging.

Uses Google Decisions API (`gemini-decision-2`) instead of CommandCode chat
completions. Decision 1 returns calibrated probabilities with **zero output
tokens** — no free-text reason/summary from the model — so this module maps
noul/choice/score answers into the CONTRACT topic `filter` shape and fills
`reason` / `summary` with short templated Chinese strings.

Request strategy: **one Decisions.create call per topic**, with three questions
sharing that topic's input (`valuable` noul, `score` rubric, `category` choice).
Questions on a shared input run in one forward pass with nearly flat latency, so
batching multiple topics into one input is unnecessary and risks cross-topic
bleed. Cost stays low (shared input billed once per topic; $0.10/1M input).

prompt_version is `v1-decision1` (bumped from chat-completions `v1`) because
mapping is probability-based and prose is templated, not model-authored.
"""
from __future__ import annotations

import re
import time
from typing import Any

from config import env_ci, redact
from filter import (
    TEXT_LIMITS,
    VALUABLE_MIN_SCORE,
    AuthError,
)
from store import now_iso

MODEL_ID = "gemini-decision-2"
PROVIDER = "gemini"
PROMPT_VERSION = "v1-decision1"
# Align with filter.VALUABLE_MIN_SCORE / SYSTEM_PROMPT: >= 60 is valuable.
# For noul, treat P(yes) >= 0.60 the same way.
NOUL_VALUABLE_THRESHOLD = 0.60

# Score rubric: 11 ordered levels (indices 0..10). Expected index * 10 -> 0..100.
SCORE_LEVEL_COUNT = 11
SCORE_LEVEL_SCALE = 10  # mapped_score = round(expected_index * SCALE)

CATEGORIES: list[str] = [
    "模型发布",
    "教程实践",
    "工具推荐",
    "论文解读",
    "资源分享",
    "行业观察",
    "本地部署",
    "硬件采购",
    "安全事件",
    "性能优化",
    "水文闲聊",
    "其他",
]

CATEGORY_CRITERIA: dict[str, str] = {
    "模型发布": "新模型、产品上线、重大版本或可用性/价格变化。",
    "教程实践": "可复现的技术深度教程、实操、踩坑经验。",
    "工具推荐": "API、开源项目、开发工具的发布或重要更新。",
    "论文解读": "论文解读、架构分析、方法对比。",
    "资源分享": "数据集、权重、高质量资源汇总（非羊毛广告）。",
    "行业观察": "公司/团队变动、诉讼、并购、监管与路线图。",
    "本地部署": "本地推理、量化、私有化部署实践。",
    "硬件采购": "GPU/算力硬件选购与评测。",
    "安全事件": "安全事故、隐私、封号风控、漏洞。",
    "性能优化": "性能、成本、吞吐对比与优化。",
    "水文闲聊": "闲聊、情绪帖、入门求助、羊毛推广、无信息量。",
    "其他": "以上都不贴切时选此项。",
}

SCORE_CRITERIA: list[str] = [
    "0: 无信息量（广告/纯水/情绪），错过无损失。",
    "1: 几乎无价值，极弱相关。",
    "2: 很弱；入门求助或重复提问。",
    "3: 偏低；碎片信息，难复现。",
    "4: 边缘；略有信息但可跳过。",
    "5: 中等；有用但非必须。",
    "6: 刚达有价值门槛；值得扫一眼。",
    "7: 明确有价值；含可核对细节。",
    "8: 高价值；发布/测评/事故等关键动态。",
    "9: 很高；资深读者不应错过。",
    "10: 必须读；重大发布或关键结论。",
]

VALUABLE_INSTRUCTIONS = (
    "该帖对 linux.do「人工智能」板块的资深技术读者是否有价值？"
    "有价值：模型/产品发布与重大更新、可复现技术深度、安全/监管事件、行业重大动态。"
    "无价值：羊毛推广、纯水闲聊、入门求助、情绪帖、账号买卖。"
    "尺度宁缺毋滥：只有错过会损失信息时才判为有价值。"
)

SCORE_INSTRUCTIONS = (
    "按 0–10 级评估信息价值（对应百分制约 0–100，阈值 6≈60）。"
    "级别越高表示越值得资深读者阅读；广告与纯水为 0–2。"
)

CATEGORY_INSTRUCTIONS = (
    "为该帖选择最贴切的中文类别。水文闲聊用于无信息量帖；都不贴切时选其他。"
)


def resolve_gemini_api_key() -> tuple[str | None, str | None]:
    """Return (key, source_label) for Gemini. Never print the key."""
    name, val = env_ci("GEMINI_API_KEY")
    if val:
        return val, f"env:{name}"
    name, val = env_ci("GOOGLE_API_KEY")
    if val:
        return val, f"env:{name}"
    return None, None


def build_topic_input(topic: dict, body_chars: int = 1200) -> str:
    """Plain-text shared input for one topic (title, meta, body, hot comments).

    Hot comments are judgment context only — Decision 1 must not summarize them.
    """
    body = (topic.get("body_text") or topic.get("excerpt") or "").strip()
    body = re.sub(r"\s+", " ", body)[:body_chars]
    tags = ", ".join(topic.get("tags") or []) or "-"
    lines = [
        f"标题: {topic.get('title') or ''}",
        (
            f"标签: {tags} | 分类: {topic.get('category') or '-'}"
            f" | 回复: {topic.get('reply_count') or 0}"
            f" | 浏览: {topic.get('views') or 0}"
            f" | 点赞: {topic.get('like_count') or 0}"
            f" | 时间: {(topic.get('created_at') or '')[:16]}"
        ),
        f"正文: {body or '(未取到正文，仅凭标题判断)'}",
    ]
    try:
        from hot_comments import format_hot_comments_for_input
        block = format_hot_comments_for_input(topic.get("hot_comments") or [])
        if block:
            lines.append(block)
    except Exception:
        pass
    return "\n".join(lines)


def build_questions() -> dict[str, dict]:
    """Three Decision questions evaluated over the same topic input."""
    return {
        "valuable": {
            "type": "noul",
            # Live API rejects dict keys true/false under criteria; put nuance in instructions.
            "instructions": VALUABLE_INSTRUCTIONS,
        },
        "score": {
            "type": "score",
            "instructions": SCORE_INSTRUCTIONS,
            "criteria": list(SCORE_CRITERIA),
        },
        "category": {
            "type": "choice",
            "instructions": CATEGORY_INSTRUCTIONS,
            "criteria": dict(CATEGORY_CRITERIA),
        },
    }


def _answer_field(answer: Any, name: str, default=None):
    if answer is None:
        return default
    if isinstance(answer, dict):
        return answer.get(name, default)
    return getattr(answer, name, default)


def _clip(text: str, key: str) -> str:
    return (text or "").strip()[: TEXT_LIMITS[key]]


def mapped_score_from_rubric(expected_index: float) -> int:
    """Map Decision score (expected 0..10 index) onto policy 0..100."""
    try:
        value = float(expected_index)
    except (TypeError, ValueError):
        return 0
    if value != value:  # NaN
        return 0
    scaled = int(round(value * SCORE_LEVEL_SCALE))
    return max(0, min(100, scaled))


def template_reason(*, valuable: bool, category: str, score: int) -> str:
    if valuable:
        text = f"有价值：{category}，分{score}"
    else:
        text = f"信息不足：{category}，分{score}"
    return _clip(text, "reason")


def template_summary(*, valuable: bool, category: str, title: str, score: int) -> str:
    short_title = re.sub(r"\s+", " ", (title or "").strip())[:80]
    if valuable:
        text = f"【{category}】{short_title}（分{score}）"
    else:
        text = f"未入选【{category}】{short_title}（分{score}）"
    return _clip(text, "summary")


def map_answers_to_verdict(
    answers: Any,
    topic: dict,
    *,
    model: str = MODEL_ID,
    prompt_version: str = PROMPT_VERSION,
) -> dict:
    """Map Decision answers -> CONTRACT filter verdict fields.

    valuable: noul P(yes) >= NOUL_VALUABLE_THRESHOLD (0.60). If noul missing,
    fall back to mapped score >= VALUABLE_MIN_SCORE (same 60 policy).
    score: rubric expected index * 10, clamped 0..100.
    category: winning choice id (Chinese label), default 其他.
    reason/summary: templated Chinese (Decision 1 has no prose tokens).
    """
    if answers is None:
        answers = {}
    elif not isinstance(answers, dict):
        # SDK response.answers may be a mapping-like object
        try:
            answers = dict(answers)
        except Exception:
            answers = {}

    noul_ans = answers.get("valuable")
    score_ans = answers.get("score")
    cat_ans = answers.get("category")

    noul_p = _answer_field(noul_ans, "noul")
    expected = _answer_field(score_ans, "score")
    choice = _answer_field(cat_ans, "choice") or ""

    score = mapped_score_from_rubric(expected if expected is not None else 0)

    if isinstance(noul_p, (int, float)) and noul_p == noul_p:
        valuable = float(noul_p) >= NOUL_VALUABLE_THRESHOLD
    else:
        valuable = score >= VALUABLE_MIN_SCORE

    category = choice if choice in CATEGORY_CRITERIA else (choice.strip() if choice else "")
    if category not in CATEGORY_CRITERIA:
        category = "其他"
    category = _clip(category, "category")

    title = topic.get("title") or ""
    reason = template_reason(valuable=valuable, category=category, score=score)
    summary = template_summary(
        valuable=valuable, category=category, title=title, score=score
    )

    confidences = {
        "valuable": _answer_field(noul_ans, "confidence"),
        "score": _answer_field(score_ans, "confidence"),
        "category": _answer_field(cat_ans, "confidence"),
    }
    noul_out = float(noul_p) if isinstance(noul_p, (int, float)) and noul_p == noul_p else None

    return {
        "valuable": bool(valuable),
        "score": score,
        "category": category,
        "reason": reason,
        "summary": summary,
        "model": model,
        "provider": PROVIDER,
        "prompt_version": prompt_version,
        # diagnostic extras (store keeps known str fields; ints/floats ignored for provider)
        "decision_noul": noul_out,
        "decision_confidence": confidences,
    }


def _usable_number(value: Any) -> bool:
    """True when mapped_score_from_rubric() would read a finite number from value."""
    if value is None:
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return number == number  # NaN


def answers_have_usable_signal(answers: Any) -> bool:
    """True when at least one of the three Decision answers carries a usable value.

    Usable: a finite noul P(yes), a finite rubric score, or a non-empty category
    choice. Partial answers (some questions missing) stay usable and keep the
    existing degradation in map_answers_to_verdict(). Empty / missing / malformed
    answers, or answers whose values are all unusable, carry no judgment: mapping
    them would silently yield score 0 / not valuable, so callers must treat them
    as a failed response instead.
    """
    if answers is None:
        return False
    if not isinstance(answers, dict):
        try:
            answers = dict(answers)
        except Exception:
            return False
    noul_p = _answer_field(answers.get("valuable"), "noul")
    expected = _answer_field(answers.get("score"), "score")
    choice = _answer_field(answers.get("category"), "choice")
    noul_ok = isinstance(noul_p, (int, float)) and noul_p == noul_p
    if noul_ok or _usable_number(expected):
        return True
    return isinstance(choice, str) and bool(choice.strip())


class InvalidDecisionResponse(RuntimeError):
    """Decision 1 answered, but with no usable answers (not persisted)."""


class DecisionFilter:
    """Filter-compatible runner backed by gemini-decision-2."""

    def __init__(self, cfg: dict, store, logger):
        self.cfg = cfg
        self.store = store
        self.log = logger
        self.last_error: str | None = None
        self.last_normalization: dict | None = None
        self._client = None

    def _filter_cfg(self) -> dict:
        return self.cfg.get("filter") or {}

    def _model(self) -> str:
        return str(self._filter_cfg().get("model") or MODEL_ID)

    def _prompt_version(self) -> str:
        return str(self._filter_cfg().get("prompt_version") or PROMPT_VERSION)

    def _get_client(self, api_key: str):
        if self._client is not None:
            return self._client
        from google import genai

        self._client = genai.Client(
            api_key=api_key,
            http_options={"api_version": "v1beta"},
        )
        return self._client

    def call_decisions(self, api_key: str, topic_input, questions: dict):
        """Invoke Decisions API once. `topic_input` may be str or multimodal parts list."""
        client = self._get_client(api_key)
        timeout_s = float(self._filter_cfg().get("timeout_s") or 180)
        attempts = int(self._filter_cfg().get("attempts") or 3)
        backoff = list(self._filter_cfg().get("backoff_s") or [4, 12, 30])
        last_exc: Exception | None = None
        for attempt_no in range(1, attempts + 1):
            try:
                return client.decisions.create(
                    model=self._model(),
                    input=topic_input,
                    questions=questions,
                )
            except Exception as exc:
                last_exc = exc
                msg = redact(str(exc)) or type(exc).__name__
                status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                if status in (401, 403) or "API_KEY" in str(exc).upper() or "UNAUTHENTICATED" in str(exc).upper():
                    raise AuthError(f"Gemini rejected the key: {msg[:200]}") from exc
                delay = backoff[min(attempt_no - 1, len(backoff) - 1)] if backoff else 4
                self.store.add_failure(
                    "filter_call",
                    msg,
                    attempt=attempt_no,
                    context={"model": self._model(), "next_delay_s": round(delay, 1)},
                )
                self.log(f"decision filter attempt {attempt_no} failed: {msg} (retry in {delay:.0f}s)")
                if attempt_no >= attempts:
                    break
                time.sleep(delay)
        raise RuntimeError(f"decision filter call failed: {redact(str(last_exc))}")

    def _stats_path(self):
        from pathlib import Path
        from decision_stats import default_path
        data_dir = (self.cfg or {}).get("_data_dir")
        return default_path(data_dir) if data_dir else default_path(Path("data"))

    def _record_stats(self, event: dict) -> None:
        try:
            from decision_stats import record_request
            record_request(self._stats_path(), event)
        except Exception as exc:
            try:
                self.log(f"decision stats write failed: {redact(str(exc))}")
            except Exception:
                pass

    def _fetch_image(self, url: str) -> bytes:
        from trusted_images import fetch
        return fetch(url)

    def _fetch_media_bytes(self, url: str) -> bytes:
        """Soft media fetch (video/audio/pdf). Does not sanitize as image."""
        import urllib.request
        from trusted_images import target
        # Reuse host allowlist from trusted_images.target
        target(url)
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "linuxdo-ai-feed/decision-media", "Accept": "*/*"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read(4_000_001)
        if len(raw) > 4_000_000:
            raise ValueError("media_too_large")
        if not raw:
            raise ValueError("empty_media")
        return raw

    def _build_multimodal_input(self, topic: dict, text: str) -> tuple:
        """Return (input_for_api, media_meta). Soft-fail non-image; never drop images."""
        from multimodal_payload import build_decision_parts
        meta = {
            "images_attached": 0,
            "images_failed": 0,
            "images_omitted": 0,
            "media_attached": 0,
            "media_failed": 0,
            "media_omitted": 0,
            "media_failed_kinds": [],
        }
        images = topic.get("images") or []
        if not images and not (topic.get("media") or []):
            return text, meta
        try:
            built = build_decision_parts(
                topic,
                text,
                self._fetch_image,
                media_fetcher=self._fetch_media_bytes,
            )
        except Exception as exc:
            # Entire multimodal build failed — fall back to text only (keep judging).
            self.log(f"decision multimodal build failed (text-only fallback): {redact(str(exc))}")
            meta["images_failed"] = len(images or [])
            return text, meta
        for key in meta:
            if key in built:
                meta[key] = built[key]
        parts = built.get("parts") or [{"type": "text", "text": text}]
        # If image attach failed entirely but we have images, still send text.
        if meta["images_attached"] == 0 and not meta["media_attached"]:
            return text, meta
        return parts, meta

    def judge_topic(self, api_key: str, topic: dict, *, snapshot_version: str | None = None) -> dict:
        cfg = self._filter_cfg()
        body_chars = int(cfg.get("body_chars") or 1200)
        topic_input_text = build_topic_input(topic, body_chars)
        topic_input, media_meta = self._build_multimodal_input(topic, topic_input_text)
        started = time.monotonic()
        error = None
        result = None
        try:
            result = self.call_decisions(api_key, topic_input, build_questions())
        except Exception as exc:
            error = redact(str(exc))
            self._record_stats(
                {
                    "topic_id": topic.get("id"),
                    "ok": False,
                    "model": self._model(),
                    "prompt_version": self._prompt_version(),
                    "latency_ms": int((time.monotonic() - started) * 1000),
                    "hot_comments": len(topic.get("hot_comments") or []),
                    "error": error,
                    **media_meta,
                }
            )
            raise
        latency_ms = int((time.monotonic() - started) * 1000)
        answers = getattr(result, "answers", None) or {}
        usage = getattr(result, "usage", None)
        input_tokens = None
        total_tokens = None
        if usage is not None:
            input_tokens = getattr(usage, "total_input_tokens", None)
            if input_tokens is None and isinstance(usage, dict):
                input_tokens = usage.get("total_input_tokens")
            total_tokens = getattr(usage, "total_tokens", None)
            if total_tokens is None and isinstance(usage, dict):
                total_tokens = usage.get("total_tokens")
        usable = answers_have_usable_signal(answers)
        self._record_stats(
            {
                "topic_id": topic.get("id"),
                "ok": usable,
                "model": self._model(),
                "prompt_version": self._prompt_version(),
                "latency_ms": latency_ms,
                "input_tokens": input_tokens,
                "total_tokens": total_tokens,
                "hot_comments": len(topic.get("hot_comments") or []),
                **media_meta,
                **({} if usable else {"error": "invalid decision response: no usable answers"}),
            }
        )
        if not usable:
            # Do not map/persist: the topic keeps its current verdict state and stays
            # eligible for a later cycle. No retry here (the paid call already ran).
            raise InvalidDecisionResponse("invalid decision response: no usable answers")
        verdict = map_answers_to_verdict(
            answers,
            topic,
            model=self._model(),
            prompt_version=self._prompt_version(),
        )
        verdict["topic_id"] = topic["id"]
        verdict["source_version"] = snapshot_version or topic.get("source_version")
        verdict["i"] = 1
        # Lightweight media diagnostics on the verdict (store may keep them as extras).
        verdict["decision_images_attached"] = media_meta.get("images_attached")
        verdict["decision_media_attached"] = media_meta.get("media_attached")
        return verdict

    def run(self, *, limit: int | None = None) -> dict:
        key, key_source = resolve_gemini_api_key()
        cfg = self._filter_cfg()
        summary = {
            "ok": True,
            "model": self._model(),
            "provider": PROVIDER,
            "prompt_version": self._prompt_version(),
            "key_present": bool(key),
            "key_source": key_source,
            "batches_ok": 0,
            "batches_partial": 0,
            "batches_processed": 0,
            "batches_failed": 0,
            "judged": 0,
            "unjudged": 0,
            "missing": 0,
            "invalid": 0,
            "ambiguous": 0,
            "unknown": 0,
            "stale": 0,
            "partial": False,
            "picked": 0,
            "error": None,
            "finished_at": now_iso(),
        }
        if not key:
            if not self.store.pending(limit=limit):
                return summary
            summary.update(ok=False, batches_failed=0, error="no API key (env GEMINI_API_KEY)")
            self.last_error = summary["error"]
            return summary

        pending, _ = self.store.dispatch_pending(limit=limit)
        if not pending:
            summary["ok"] = True
            return summary

        # One Decisions request per topic; batch_size only caps topics per cycle chunk.
        batch_size = int(cfg.get("batch_size") or 8)
        for start in range(0, len(pending), batch_size):
            selected = pending[start : start + batch_size]
            batch, expected_filters = self.store.capture_dispatch([t["id"] for t in selected])
            if not batch:
                continue
            snapshot = {int(t["id"]): t.get("source_version") for t in batch}
            chunk_ok = True
            chunk_judged = 0
            for topic in batch:
                tid = int(topic["id"])
                try:
                    verdict = self.judge_topic(
                        key, topic, snapshot_version=snapshot.get(tid)
                    )
                except AuthError as exc:
                    summary.update(
                        ok=False,
                        batches_failed=summary["batches_failed"] + 1,
                        error=str(exc),
                    )
                    self.last_error = str(exc)
                    self.store.add_failure(
                        "filter_auth", str(exc), context={"model": self._model()}
                    )
                    self.store.save()
                    return summary
                except Exception as exc:
                    chunk_ok = False
                    summary.update(
                        ok=False,
                        batches_failed=summary["batches_failed"] + 1,
                        error=str(exc),
                    )
                    self.last_error = str(exc)
                    self.store.add_failure(
                        "filter_batch",
                        str(exc),
                        context={"model": self._model(), "topic_id": tid},
                    )
                    summary["unjudged"] += 1
                    summary["missing"] += 1
                    continue

                status = self.store.set_verdict(
                    verdict["topic_id"],
                    verdict,
                    source_version=verdict.get("source_version"),
                    expected_filter=expected_filters[tid],
                    avoid_luna_reserved=True,
                )
                if status == "stale":
                    summary["stale"] += 1
                    self.store.add_failure(
                        "filter_stale_verdict",
                        "model answer arrived for an older source version",
                        context={
                            "topic_id": verdict["topic_id"],
                            "judged_version": verdict.get("source_version"),
                            "current_version": (self.store.get(verdict["topic_id"]) or {}).get(
                                "source_version"
                            ),
                        },
                    )
                    continue
                summary["judged"] += 1
                chunk_judged += 1
                if verdict["valuable"]:
                    summary["picked"] += 1
                time.sleep(0.15)

            summary["batches_processed"] += 1
            if chunk_ok and chunk_judged:
                summary["batches_ok"] += 1
            elif not chunk_ok:
                summary["batches_partial"] += 1
            time.sleep(0.5)

        gaps_total = (
            summary["missing"]
            + summary["invalid"]
            + summary["ambiguous"]
            + summary["unknown"]
        )
        summary["partial"] = bool(gaps_total)
        if summary["batches_failed"]:
            summary["ok"] = False
        elif summary["partial"]:
            summary["ok"] = False
            summary["error"] = (
                f"partial filter result: {summary['invalid']} invalid, "
                f"{summary['ambiguous']} ambiguous, {summary['missing']} missing, "
                f"{summary['unknown']} unknown"
            )
        elif summary["batches_processed"] and not summary["judged"]:
            summary["ok"] = False
            summary["error"] = summary.get("error") or "no verdict landed on the current source version"
        self.store.save()
        return summary


def is_decision_filter_config(cfg: dict | None) -> bool:
    """True when filter.provider or filter.model selects Decision 1."""
    filt = (cfg or {}).get("filter") or {}
    provider = str(filt.get("provider") or "").strip().lower()
    model = str(filt.get("model") or "").strip().lower()
    if provider in {"gemini_decision", "gemini-decision", "gemini"}:
        return True
    if model in {MODEL_ID, "gemini-decision-1", "gemini-decision-2"}:
        return True
    return False
