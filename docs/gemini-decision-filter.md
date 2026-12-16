# Gemini Decision 1 filter path

Re-host default for the shared-box writer. Selects Decisions API model
`gemini-decision-2` instead of CommandCode chat completions.

## Selection

`pipeline._build_filter` uses `decision_filter.DecisionFilter` when:

- `filter.provider` is `gemini_decision` / `gemini-decision` / `gemini`, or
- `filter.model` is `gemini-decision-2` (legacy `gemini-decision-1` still selects this path)

Otherwise the existing CommandCode `Filter` remains. `future_flex` is unchanged
and stays off unless explicitly enabled (not part of this re-host).

## Config

- **Committed** `config.json`: still `provider: commandcode` so clones keep the
  historical default.
- **Runtime** `/workspace/linuxdo-ai-feed-runtime/config.json`: `provider:
  gemini_decision`, `model: gemini-decision-2`, `prompt_version: v1-decision1`.
- Env overrides: `LINUXDO_AI_FILTER_PROVIDER`, `LINUXDO_AI_FILTER_MODEL`,
  key via `GEMINI_API_KEY` (or `GOOGLE_API_KEY`).

## Mapping (no model prose)

One `decisions.create` call per topic with three questions on shared input:

| Field | Source |
| --- | --- |
| `valuable` | noul `P(yes) >= 0.60` (fallback: mapped score >= 60) |
| `score` | score rubric indices 0–10 → `round(expected * 10)` in 0–100 |
| `category` | choice among Chinese labels (+ `其他`) |
| `reason` / `summary` | templated Chinese from valuable+category+title+score |

Provider metadata: `model=gemini-decision-2`, `provider=gemini`,
`prompt_version=v1-decision1`.

## Hot comments

Collector extracts replies from `post_stream.posts` (excluding OP) and keeps the
top N by heat:

`heat = like_count * 10 + reply_count * 3 + max(score, 0)`

Stored / API / UI field: **`hot_comments`** (array). Each row:

| Field | Meaning |
| --- | --- |
| `post_number` | Discourse post number |
| `username` | author |
| `like_count` | likes on the reply |
| `reply_count` | nested reply count |
| `score` | Discourse post score (if present) |
| `heat` | computed ranking score |
| `excerpt` | plain-text snippet (≤280 chars) |

Also injected into Decision 1 shared text input as judgment context only — the
model is **not** asked to summarize comments.

Preview DOM: `#d-hot` / `#d-hotlist` (`.drawer__hot`).

## Multimodal

When a topic has `images` (and optional `media` for video/audio/pdf), Decision 1
`input` is a content-part list: text first, then images (`type: image`, JPEG
from `trusted_images`), then soft-attempted extra media. A video/audio/PDF
failure never drops already-attached images; text-only fallback if the whole
multimodal build fails.

`multimodal_payload.build_decision_parts` is the builder; OP image discovery
runs for Decision 1 even when `future_flex.images_enabled` is false.

## Stats (≤200MB)

Path: `data/decision_stats.jsonl` (under the runtime data dir).

Each Decision 1 request appends a compact row (`at`, `topic_id`, `ok`,
`latency_ms`, token counts, image/media counters, `hot_comments` count, …).
`decision_stats.record_request` enforces **MAX_BYTES = 200 MiB**: trim low-value
fields on older rows first, then drop oldest rows. Never blunt-wipes recent data.
