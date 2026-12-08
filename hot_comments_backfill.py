"""Paced backfill of `hot_comments` / `media` for snapshot topics whose detail was
already fetched (mostly via RSS) before hot comments existed.

Selection (pure, no I/O): topics that
  * are already `detail_fetched` (topics still missing their body are the normal detail
    phase's job, and that phase already stores hot_comments),
  * do not have a `hot_comments` list yet,
  * have replies (`reply_count > 0`),
  * are `picked` first (newest first by created_at, then id), then `pending` (newest first),
  * have not exhausted their attempts (`hot_comments_backfill.attempts < max_attempts`).

Writes are narrow: only `hot_comments`, `media` and the attempt marker
`hot_comments_backfill`. `body_text`, `detail_fetched`, `detail_source` and
`source_version` are never touched here (so a judged topic is not re-queued).
Read-only toward linux.do: it reuses the collector's GET-only detail parsers.
"""
from __future__ import annotations

MARKER = "hot_comments_backfill"
STATE_PRIORITY = ("picked", "pending")


def _attempts(topic: dict) -> int:
    marker = topic.get(MARKER)
    if not isinstance(marker, dict):
        return 0
    try:
        return max(0, int(marker.get("attempts") or 0))
    except (TypeError, ValueError):
        return 0


def eligible(topic: dict, *, max_attempts: int = 3) -> bool:
    if not isinstance(topic, dict) or type(topic.get("id")) is not int:
        return False
    if topic.get("state") not in STATE_PRIORITY:
        return False
    if not topic.get("detail_fetched"):
        return False
    if isinstance(topic.get("hot_comments"), list):
        return False
    try:
        replies = int(topic.get("reply_count") or 0)
    except (TypeError, ValueError):
        replies = 0
    if replies <= 0:
        return False
    return _attempts(topic) < max(1, int(max_attempts))


def select_backfill_candidates(topics, *, limit: int, max_attempts: int = 3) -> list[int]:
    if limit <= 0:
        return []
    rows = [t for t in topics if eligible(t, max_attempts=max_attempts)]
    # newest first, then picked before pending (stable sort keeps the newest-first order)
    rows.sort(key=lambda t: (str(t.get("created_at") or ""), int(t["id"])), reverse=True)
    rows.sort(key=lambda t: STATE_PRIORITY.index(t.get("state")))
    return [int(t["id"]) for t in rows[:limit]]


def backfill_budget(cfg_fetch: dict, *, detail_budget: int, detail_used: int) -> int:
    """Slots for the backfill this cycle: its own cap, and never more than what is
    left of the shared per-cycle detail budget."""
    if cfg_fetch.get("hot_comments_backfill_enabled") is not True:
        return 0
    cap = max(0, int(cfg_fetch.get("hot_comments_backfill_max_per_cycle", 5)))
    remaining = max(0, int(detail_budget) - max(0, int(detail_used)))
    return min(cap, remaining)
