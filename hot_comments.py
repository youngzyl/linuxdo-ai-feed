"""Select and format high-heat Discourse replies for Decision 1 + reader preview.

Heat ranking (higher = hotter), matching fields Discourse already returns on posts:
  heat = like_count * 10 + reply_count * 3 + max(score, 0)

OP (post_number == 1) is excluded. Top N by heat, not chronological.
Decision 1 must NOT summarize these — they are judgment context only.
"""
from __future__ import annotations

import re

DEFAULT_TOP_N = 5
EXCERPT_CHARS = 280
# Cap characters of hot-comment text injected into the Decision shared input.
INPUT_SECTION_CHARS = 1600


def _html_to_text(html: str) -> str:
    """Minimal HTML → text (avoid importing collector; keeps this module leaf-like)."""
    if not html:
        return ""
    try:
        from html.parser import HTMLParser

        class _T(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.parts: list[str] = []

            def handle_data(self, data):
                if data:
                    self.parts.append(data)

        parser = _T()
        parser.feed(html)
        return "".join(parser.parts)
    except Exception:
        return re.sub(r"<[^>]+>", " ", html)


def comment_heat(post: dict | None) -> int:
    """Integer heat score for one Discourse post row."""
    if not isinstance(post, dict):
        return 0
    likes = int(post.get("like_count") or 0)
    replies = int(post.get("reply_count") or 0)
    try:
        score = float(post.get("score") or 0)
    except (TypeError, ValueError):
        score = 0.0
    if score != score:  # NaN
        score = 0.0
    return likes * 10 + replies * 3 + int(max(score, 0))


def _excerpt_from_post(post: dict, *, limit: int = EXCERPT_CHARS) -> str:
    cooked = post.get("cooked") or ""
    text = _html_to_text(cooked) if cooked else ""
    if not text:
        text = str(post.get("blurb") or post.get("raw") or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def select_hot_comments(
    posts: list | None,
    *,
    top_n: int = DEFAULT_TOP_N,
    excerpt_chars: int = EXCERPT_CHARS,
) -> list[dict]:
    """Return top-N non-OP posts as stable preview/API dicts.

    Field names (API + UI):
      hot_comments: [
        {
          post_number, username, like_count, reply_count, score, heat, excerpt
        },
        ...
      ]
    """
    rows: list[tuple[int, int, dict]] = []
    for post in posts or []:
        if not isinstance(post, dict):
            continue
        try:
            post_number = int(post.get("post_number") or 0)
        except (TypeError, ValueError):
            continue
        if post_number <= 1:
            continue
        heat = comment_heat(post)
        # Stable tie-break: higher post_number first among equals (newer).
        rows.append((heat, post_number, post))
    rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    out: list[dict] = []
    for heat, post_number, post in rows[: max(0, int(top_n))]:
        try:
            likes = int(post.get("like_count") or 0)
        except (TypeError, ValueError):
            likes = 0
        try:
            replies = int(post.get("reply_count") or 0)
        except (TypeError, ValueError):
            replies = 0
        try:
            score_val = float(post.get("score") or 0)
        except (TypeError, ValueError):
            score_val = 0.0
        out.append(
            {
                "post_number": post_number,
                "username": str(post.get("username") or "")[:64],
                "like_count": likes,
                "reply_count": replies,
                "score": round(score_val, 2) if score_val == score_val else 0,
                "heat": int(heat),
                "excerpt": _excerpt_from_post(post, limit=excerpt_chars),
            }
        )
    return out


def format_hot_comments_for_input(
    comments: list[dict] | None,
    *,
    max_chars: int = INPUT_SECTION_CHARS,
) -> str:
    """Plain-text block for Decision shared input. Empty string when none."""
    if not comments:
        return ""
    lines = ["高热评论（按热度，仅供判断上下文，勿总结）:"]
    used = len(lines[0]) + 1
    for index, comment in enumerate(comments, 1):
        excerpt = re.sub(r"\s+", " ", str(comment.get("excerpt") or "")).strip()
        if not excerpt:
            continue
        header = (
            f"{index}. @{comment.get('username') or '-'} "
            f"# {comment.get('post_number') or '?'} "
            f"赞{comment.get('like_count') or 0} "
            f"回复{comment.get('reply_count') or 0} "
            f"热度{comment.get('heat') or 0}"
        )
        # Reserve room for header + newline + excerpt snippet.
        remaining = max_chars - used - len(header) - 2
        if remaining < 40:
            break
        snippet = excerpt[:remaining]
        block = f"{header}\n{snippet}"
        lines.append(block)
        used += len(block) + 1
    if len(lines) == 1:
        return ""
    return "\n".join(lines)


def extract_media_refs(posts: list | None, *, limit: int = 6) -> list[dict]:
    """Best-effort media URLs from OP cooked HTML (video/audio/pdf). Soft-fail friendly.

    Returns [{kind, url, mime_hint}] with kind in image|video|audio|pdf|other.
    Images are normally handled via op_images; this catches file/video/audio links.
    """
    from html.parser import HTMLParser
    from urllib.parse import urljoin, urlsplit

    class MediaParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.items: list[dict] = []

        def _add(self, kind: str, url: str, mime_hint: str = ""):
            if not url or len(self.items) >= limit:
                return
            absolute = urljoin("https://linux.do/", url)
            try:
                parts = urlsplit(absolute)
            except Exception:
                return
            if parts.scheme not in ("http", "https") or not parts.hostname:
                return
            host = parts.hostname.lower()
            if host not in {
                "linux.do",
                "cdn.linux.do",
                "cdn.ldstatic.com",
                "cdn3.ldstatic.com",
            }:
                return
            if any(item["url"] == absolute for item in self.items):
                return
            self.items.append({"kind": kind, "url": absolute, "mime_hint": mime_hint})

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == "video":
                self._add("video", a.get("src") or "", a.get("type") or "video/mp4")
            elif tag == "source":
                src = a.get("src") or ""
                mime = (a.get("type") or "").lower()
                if mime.startswith("video/"):
                    self._add("video", src, mime)
                elif mime.startswith("audio/"):
                    self._add("audio", src, mime)
            elif tag == "audio":
                self._add("audio", a.get("src") or "", a.get("type") or "audio/mpeg")
            elif tag == "a":
                href = a.get("href") or ""
                lower = href.lower()
                if lower.endswith(".pdf") or "application/pdf" in (a.get("type") or ""):
                    self._add("pdf", href, "application/pdf")
                elif re.search(r"\.(mp4|webm|mov)(\?|$)", lower):
                    self._add("video", href, "")
                elif re.search(r"\.(mp3|wav|ogg|m4a|flac)(\?|$)", lower):
                    self._add("audio", href, "")

    op = next(
        (
            post
            for post in (posts or [])
            if isinstance(post, dict) and int(post.get("post_number") or 0) == 1
        ),
        None,
    )
    if not op:
        return []
    parser = MediaParser()
    try:
        parser.feed(op.get("cooked") or "")
    except Exception:
        return []
    return parser.items[:limit]


