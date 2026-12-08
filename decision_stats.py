"""Gemini Decision 1 request stats with an explicit ≤200MB on-disk budget.

Stores one JSONL file (default: data/decision_stats.jsonl). Each write appends a
compact request row, then compacts older / low-value fields if the file would
exceed MAX_BYTES. Compaction order (retain useful detail as long as possible):

  1. Drop low-value diagnostic fields on oldest rows (error detail, modalities)
  2. Drop medium fields (latency breakdown leftovers, prompt_version)
  3. Drop oldest full rows until under budget

Never blunt-wipes recent rows first.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

MAX_BYTES = 200 * 1024 * 1024  # 200 MiB hard cap
# Soft trigger starts compaction a little early so a burst cannot overshoot far.
SOFT_BYTES = int(MAX_BYTES * 0.95)

# Fields dropped first on older rows (least useful for long-term accounting).
LOW_VALUE_FIELDS = (
    "error",
    "modalities",
    "media_failed_kinds",
    "prompt_feedback",
)
MEDIUM_VALUE_FIELDS = (
    "prompt_version",
    "images_omitted",
    "media_omitted",
    "key_source",
)

_lock = threading.Lock()


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def default_path(data_dir: str | Path | None = None) -> Path:
    base = Path(data_dir) if data_dir else Path("data")
    return base / "decision_stats.jsonl"


def _row_bytes(row: dict) -> int:
    return len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1


def compact_rows(rows: list[dict], *, max_bytes: int = MAX_BYTES) -> list[dict]:
    """Return a copy of rows whose serialized size is ≤ max_bytes."""
    if not rows:
        return []
    working = [dict(r) for r in rows]

    def total() -> int:
        return sum(_row_bytes(r) for r in working)

    if total() <= max_bytes:
        return working

    # Pass 1: strip low-value fields from oldest → newest until under soft budget.
    for field_group in (LOW_VALUE_FIELDS, MEDIUM_VALUE_FIELDS):
        if total() <= max_bytes:
            break
        for row in working:
            changed = False
            for key in field_group:
                if key in row:
                    row.pop(key, None)
                    changed = True
            if changed and total() <= max_bytes:
                break

    # Pass 2: drop oldest full rows.
    while working and total() > max_bytes:
        working.pop(0)
    return working


def load_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def _atomic_rewrite(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".decision_stats.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def record_request(
    path: Path | str,
    event: dict[str, Any],
    *,
    max_bytes: int = MAX_BYTES,
) -> dict:
    """Append one Decision 1 request stat and enforce the byte budget.

    Returns a small summary: {ok, path, bytes, rows, compacted}.
    """
    path = Path(path)
    row = {
        "at": event.get("at") or now_iso(),
        "topic_id": event.get("topic_id"),
        "ok": bool(event.get("ok")),
        "model": event.get("model") or "gemini-decision-1",
        "latency_ms": event.get("latency_ms"),
        "input_tokens": event.get("input_tokens"),
        "total_tokens": event.get("total_tokens"),
        "images_attached": int(event.get("images_attached") or 0),
        "images_failed": int(event.get("images_failed") or 0),
        "images_omitted": int(event.get("images_omitted") or 0),
        "media_attached": int(event.get("media_attached") or 0),
        "media_failed": int(event.get("media_failed") or 0),
        "media_omitted": int(event.get("media_omitted") or 0),
        "hot_comments": int(event.get("hot_comments") or 0),
        "prompt_version": event.get("prompt_version"),
    }
    if event.get("error"):
        row["error"] = str(event["error"])[:240]
    if event.get("media_failed_kinds"):
        row["media_failed_kinds"] = list(event["media_failed_kinds"])[:8]
    if event.get("modalities"):
        row["modalities"] = event["modalities"]

    with _lock:
        size_before = file_size(path)
        # Fast path: append when clearly under soft budget.
        if size_before + _row_bytes(row) < min(SOFT_BYTES, max_bytes):
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                fh.write("\n")
            return {
                "ok": True,
                "path": str(path),
                "bytes": file_size(path),
                "rows": None,
                "compacted": False,
            }

        rows = load_rows(path)
        rows.append(row)
        compacted = compact_rows(rows, max_bytes=max_bytes)
        _atomic_rewrite(path, compacted)
        return {
            "ok": True,
            "path": str(path),
            "bytes": file_size(path),
            "rows": len(compacted),
            "compacted": len(compacted) < len(rows) or size_before >= SOFT_BYTES,
        }


def enforce_budget(path: Path | str, *, max_bytes: int = MAX_BYTES) -> dict:
    """Periodic / manual compaction without appending."""
    path = Path(path)
    with _lock:
        rows = load_rows(path)
        compacted = compact_rows(rows, max_bytes=max_bytes)
        if compacted != rows:
            _atomic_rewrite(path, compacted)
        return {
            "ok": True,
            "path": str(path),
            "bytes": file_size(path),
            "rows": len(compacted),
            "removed": len(rows) - len(compacted),
        }
