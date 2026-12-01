# Step 2 — Topic Detection + Research Foundation (run instructions)

Design: `DESIGN-CHATGPT-v2.md` (§1.4, §6 Step 2). This step takes a job
from `DETECTED` to `RESEARCHING`: it detects the video's topic from its
title and gathers **>= 30 evidence-backed keyword candidates** for that
topic. No scoring yet (Step 4), no SEO pack (Step 5), and **no writes to
YouTube** — the only network calls are the public autocomplete endpoint
(read-only) and Data API reads with the channel's own read-only token.

## Layout

```
agents/topic_detector.py   title -> topic (config topics; needs-review rules)
agents/research.py         candidate gathering, persistence, pipeline, CLI
database/viral_seo.db      same DB; new tables job_topics,
                           keyword_candidates, candidate_evidence
                           (Step 1 tables untouched)
tests/test_step2.py        credential-free unit tests (faked sources)
```

## Topic detection rules

- Config `topic_keywords` are matched on word boundaries; a match inside
  a longer topic phrase is dropped (longest phrase wins).
- Exactly one topic -> `detected`. Two or more -> `ambiguous`.
  None -> `no_match`. Both non-detected outcomes are **needs-review**:
  the job moves to `FAILED` with a `needs_review:` error — the topic is
  never silently guessed.
- The title format (`Class - N || <Chapter> By <Teacher> || ...`) is
  parsed for class number, chapter phrase and teacher. For a no-match
  title the chapter phrase is stored as a *suggestion* in the evidence
  (e.g. "Number System" — a real chapter on this channel that is not in
  the config topic list), never as the topic itself.
- A human override (`--topic`) is recorded with status `override` and
  requeues a needs-review job (`FAILED -> DETECTED -> ... -> RESEARCHING`).

## Candidate sources (every candidate carries its evidence)

| Source | What it is |
|---|---|
| `youtube_autocomplete` | Public YouTube suggest endpoint for seed queries built from topic + modifiers + config audience + teacher name. Evidence: seed + rank + raw suggestion. |
| `related_search` | Depth-2 autocomplete expansion of the strongest topic-bearing suggestions ("searches related to" — the results-page block has no free API). Evidence: parent query + the seed that produced it. |
| `channel_title` | Phrases from the channel's own same-topic titles (registry). Evidence: how many videos use the phrase. |
| `channel_tags` | Tags on the channel's own same-topic videos via the owner's read-only token (own tags are owner-visible; competitor tags are Step 3). Evidence: frequency + example video IDs. |

Candidates are deduped case-insensitively; evidence from multiple
sources merges onto one candidate. Structural noise is filtered
(empty, > 100 chars, bare `Class - N` labels). Nothing is invented —
a phrase no source returned cannot become a candidate.

## Running it

```bash
cd ~/workspace/seo-agent

# run Step 2 for one video (must already be in the registry;
# a job is created for it if needed — explicit per-video instruction)
./venv/bin/python -m agents.research --run VIDEO_ID --channel gagan_fan_club

# rescue a needs-review job with a human-chosen topic
./venv/bin/python -m agents.research --run VIDEO_ID --topic "Percentage"

# inspect the stored topic + candidate list (with evidence counts)
./venv/bin/python -m agents.research --show VIDEO_ID --channel gagan_fan_club

# tests (no credentials, no network)
./venv/bin/python -m unittest discover -s tests -v
```

Exit codes: `0` = researched (or shown), `1` = needs-review / failed
job, `2` = usage/config/unknown-video error.

Re-running `--run` on a job already in `RESEARCHING` refreshes its
topic + candidates in place. A job already past `RESEARCHING` is
refused (Step 2 never moves a job backwards).

## Verified live (2026-12-01)

Smoke test on baselined video `vmcGpJoO7J4` ("Class - 21 || Percentage
By Gagan Pratap || ..."): topic `Percentage` detected (class 21),
**253 candidates** persisted with 284 evidence rows — 128 candidates
with autocomplete evidence, 50 related-search, 92 channel-tags,
1 channel-title phrase (`percentage by gagan pratap`, used by 27
videos); 18 candidates backed by more than one source. Job ended in
`RESEARCHING`. All 30 unit tests pass (15 Step 1 + 15 Step 2).
