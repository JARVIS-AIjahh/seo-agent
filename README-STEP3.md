# Step 3 — Competitor Intelligence (run instructions)

Design: `DESIGN-CHATGPT-v2.md` (§1.4, §6 Step 3, §8). For a job's
detected topic this step finds the top ~20 competing YouTube videos
and records per-video evidence: title, channel, publish date, view
count, **views/day velocity**, like/comment counts where returned.
**No writes to YouTube** — only Data API reads with the channel's
read-only token.

## Layout

```
agents/competitors.py    harvest (cached), persistence, pipeline link, CLI
database/viral_seo.db    same DB; new tables competitor_cache,
                         competitor_videos, competitor_topic_videos,
                         job_competitor_evidence (Step 1-2 tables intact)
tests/test_step3.py      credential-free unit tests (faked API)
```

## How a harvest works

1. **Queries** (deterministic, config-driven): the bare topic plus
   topic + the channel's primary audience — e.g. `Percentage` and
   `Percentage ssc cgl`. Each `search.list` call costs **100 quota
   units**, `order=viewCount`, 50 results per query.
2. **Details**: `videos.list` (1 unit per 50-video batch) for
   snippet + statistics.
3. **Exclusions**: the channel's OWN videos (channel intelligence,
   Step 2 — not competitors).
4. **Topical filter**: view-ordered search returns global-viral noise
   for broad topics (a "1-100 Percent" noodle challenge out-views
   every SSC class). A video qualifies only if (a) a niche query
   returned it, or (b) its title/API-tags contain the topic AND a
   niche signal (config audience/niche tokens + `math`, `hindi`).
5. **Ranking**: views desc, then views/day desc, then video ID —
   deterministic. Top 20 are stored with rank + velocity snapshot.

## Honesty rules (DESIGN §8)

- **Tags are recorded only when the API returns them** in
  `videos.list`. Missing tags are stored as `tags = NULL`,
  `tags_available = 0` — never fabricated or inferred from titles.
- Missing like/comment counts (hidden by owners) stay NULL.
- Velocity is views / age-in-days (age floored at 1 day); missing
  inputs → NULL velocity, never a guessed number.

## Quota cache

Harvests are cached per (channel, topic) in `competitor_cache` for
**24 hours**. A repeat harvest — including `--run` for another job on
the same topic — makes **no API calls** and reports
`quota_units = 0`. `--refresh` forces a new harvest. Every harvest
records the units it consumed (a fresh Percentage harvest = 202:
2 × 100 search + 2 × 1 videos.list).

## State machine wiring

Competitor evidence attaches to a job **while it is in RESEARCHING**
— the design's machine gives Step 3 no transition (RESEARCHING →
SCORING is Step 4), so attaching never moves the job. Links live in
`job_competitor_evidence` for Step 4's CompetitorEvidence component.

## Running it

```bash
cd ~/workspace/seo-agent

# harvest a topic + link every RESEARCHING job on it
./venv/bin/python -m agents.competitors --run-topic Percentage

# harvest one video's topic + link the evidence to its job
./venv/bin/python -m agents.competitors --run VIDEO_ID

# force a fresh harvest (costs search quota)
./venv/bin/python -m agents.competitors --run-topic Percentage --refresh

# inspect stored data (no API calls)
./venv/bin/python -m agents.competitors --show-topic Percentage
./venv/bin/python -m agents.competitors --show VIDEO_ID

# tests (no credentials, no network)
./venv/bin/python -m unittest discover -s tests -v
```

Exit codes: `0` = ok, `2` = usage/config/state error.

## Config fix shipped with this step

Step 2 found 139/227 baselined titles in needs-review because the
config topic list lacked the channel's real chapters. The chapters
were harvested from the baselined titles themselves and added to
`topic_keywords` in `config/channels/gagan_fan_club.json` (26 topics
total): Number System, Compound Interest, Mixture & Alligation,
Time Speed Distance, Calculation and Simplification, Discount,
Simple Interest, Ratio and Proportion, Average, Pipe and Cistern,
Train, Partnership, Boat & Stream, Problems on Ages, Dishonest
Shopkeeper, Coordinate Geometry, Installment. Detection over the
baseline is now **216/227 detected**; the 11 remaining no-matches are
non-class test/junk uploads (HLS tests, "1", "2", "3", telegram promos).

## Verified live (2026-12-01)

- `--run-topic Percentage` (refreshed after the topical filter was
  added): 20 topical competitors stored, **202 quota units**; #1
  Rakesh Yadav's Percentage (29.36M views, 8,776.62/day, tags
  returned), then Kadaura ki Pathshala (28.60M, 33,526.27/day),
  vt.physics (26.39M, 39,267.76/day, tags not returned), Aditya
  Ranjan / SelectionWay (20.91M), Dear Sir (16.01M)… 40 job-evidence
  links across 2 jobs. The pre-filter harvest had ranked a Buldak
  noodle video #1 — the filter exists because of that run.
- Per-video live test used an **UNLISTED** video per Boss's standing
  instruction: `0WY_K69fMao` ("HLS ingestion stability test
  (unlisted)") — Step 2 with a human `--topic Percentage` override
  took it to RESEARCHING (253 candidates), then
  `agents.competitors --run 0WY_K69fMao` linked all 20 competitors
  **from cache, 0 quota units**. (Topic-level `--run-topic` also
  linked the earlier public Step 2 smoke-test job `vmcGpJoO7J4`.)
- All 48 unit tests pass (15 Step 1 + 18 Step 2 + 15 Step 3).
