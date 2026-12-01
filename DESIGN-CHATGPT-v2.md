# Viral Tag Finder + Full SEO Agent — DESIGN v2 (ChatGPT-approved)

**Status:** Approved design (ChatGPT, via Boss's order, 2026-12-01). This document supersedes
the draft in `DESIGN.md` wherever the two differ.
**First deployment:** GAGAN FAN CLUB 2.0 (Hindi SSC/Bank/Railway maths classes by Gagan Pratap;
owner account owner@example.com; 164 existing videos).
**Hard constraint:** zero vidIQ credits. The agent computes its **own** tag score from free
public signals (see §8, Honest Limits).

---

## 1. Architecture

```
config/channels/<channel>.json
        │
        ▼
┌──────────────────┐     ┌────────────────────┐
│ Channel Manager  │────▶│ Upload Watcher     │
│ (per-channel     │     │ (Data API uploads- │
│  JSON config)    │     │  playlist polling) │
└──────────────────┘     └─────────┬──────────┘
                                   │ new video detected
                                   ▼
                        ┌──────────────────────┐
                        │ Video Intake +       │
                        │ State Manager        │
                        │ (SQLite state        │
                        │  machine, job queue) │
                        └─────────┬────────────┘
                                  ▼
        ┌─────────────────────────────────────────────┐
        │ Shared SEO Engine                           │
        │  • Autocomplete / Suggest research          │
        │  • Competitor Intelligence                  │
        │  • Related searches                         │
        │  • Channel Intelligence (own proven tags)   │
        └─────────┬───────────────────────────────────┘
                  ▼
        ┌──────────────────┐   ┌──────────────────┐
        │ VIRAL-SCORE      │──▶│ SEO Generator    │
        │ Engine           │   │ (title, desc,    │
        │ (deterministic)  │   │  tags)           │
        └──────────────────┘   └────────┬─────────┘
                                        ▼
                               ┌──────────────────┐
                               │ Quality Auditor  │
                               │ (rule checks,    │
                               │  limits, policy) │
                               └────────┬─────────┘
                                        ▼
                               ┌──────────────────┐
                               │ Approval Policy  │
                               │ (Mode 1/2/3)     │
                               └────────┬─────────┘
                                        ▼
                               ┌──────────────────┐
                               │ YouTube Data API │
                               │ Publisher        │
                               │ (Studio=fallback)│
                               └────────┬─────────┘
                                        ▼
                               ┌──────────────────┐
                               │ Post-publish     │
                               │ Verification +   │
                               │ Rollback snapshot│
                               └──────────────────┘
```

### 1.1 Channel Manager
- One JSON config per channel under `config/channels/`. Nothing channel-specific is
  hard-coded in the agents; running on another channel = new config + that channel's own
  OAuth token.
- Loads and **validates** the config at startup (required keys, types, value ranges) and
  fails fast with a clear error on a bad config.

### 1.2 Upload Watcher
- **Primary:** YouTube Data API, authenticated, polling the channel's **uploads playlist**
  (`channels.list(mine=true)` → `contentDetails.relatedPlaylists.uploads`, then
  `playlistItems.list`) every **5 minutes**.
- **Backup:** channel RSS feed poll (cheap; but RSS only lists public videos, so it can
  never be the primary route for an Unlisted-first channel).
- Detects **Public and Unlisted** uploads (the uploads playlist includes both; Private is
  excluded by config `process_private: false`).
- **Dedupes on video ID** against the SQLite registry — a video is detected exactly once,
  no matter how many polls see it.
- **Baseline rule:** on the very first run for a channel, all currently existing videos
  (164 for GAGAN FAN CLUB 2.0) are registered as *known* and get **no jobs** — the agent
  never retro-processes the back catalogue unless explicitly told to (backfill is a
  separate, later decision).

### 1.3 Video Intake + State Manager
- SQLite database `database/viral_seo.db`: `videos` registry + `jobs` table.
- Every detected video gets a **persistent job record immediately** (Safety Rule 1).
- Job state machine:

```
DETECTED → WAITING → ANALYZING → RESEARCHING → SCORING → GENERATING
        → VALIDATING → APPROVAL_PENDING → APPLYING → VERIFIED
        → FAILED   (from any state, with error recorded)
```

- State transitions are validated — an illegal jump (e.g. DETECTED → APPLYING) is rejected
  and logged.

### 1.4 Shared SEO Engine (research)
- **Autocomplete:** YouTube/Google suggest endpoints for seed keywords + topic variants.
- **Competitor Intelligence:** tags/metadata of top competing channels' videos on the same
  topic (see §8 — not always retrievable).
- **Related searches:** "searches related to" expansions of proven queries.
- **Channel Intelligence:** the channel's own historically proven tags and performance.

### 1.5 VIRAL-SCORE Engine
Deterministic Python scoring — see §2. Every keyword gets an **evidence record**
(the raw signals behind its score) and a **confidence** value, stored with the job so any
score can be audited later. No LLM in the scoring path.

### 1.6 SEO Generator
Builds the pack: title (template-checked), keyword-rich description (chapter summary,
what-you-learn, formulas, exam keywords, hashtags), and the tag set — highest-scored tags
first, packed into the character budget from config (`max_tag_characters: 500`).

### 1.7 Quality Auditor
Rule checks before anything is applied: tag/title/description limits, keyword present in
title + description + tags (the ≥25/50 SEO self-check), no banned/irrelevant terms,
channel-config conformity. A failed audit blocks application.

### 1.8 Approval Policy
See §4. Gates the APPLYING state according to the channel's automation mode.

### 1.9 Publisher
- **Primary:** YouTube Data API `videos.update`.
- **Fallback:** manual edit in YouTube Studio (human), if the API route is unavailable.
- Before every write: read the existing `snippet` + `status` first, and **preserve**
  `categoryId`, default language, and every field we are not intentionally changing —
  `videos.update` **overwrites omitted fields**, so the full snippet is always sent back.
- A **rollback snapshot** (the complete pre-write snippet/status) is stored with the job
  before applying.

### 1.10 Post-publish Verification
After applying, re-read the video from the API and confirm title/description/tags match
what was sent → job becomes VERIFIED. Mismatch → FAILED with diff recorded; the rollback
snapshot allows restoring the original metadata.

---

## 2. VIRAL-SCORE (model `VIRAL-SCORE-v1`)

```
VS = 0.35·Demand + 0.25·CompetitionWeakness + 0.25·Relevance
   + 0.10·CompetitorEvidence + 0.05·ChannelFit
```

- Every component is scored **0–100**; VS is therefore 0–100.
- **Deterministic:** same evidence in → same score out. Implemented in plain Python; no
  randomness, no LLM.
- **Demand** — strength of search demand signals (autocomplete presence/prominence,
  related-search frequency).
- **CompetitionWeakness** — how beatable the current top results are (inverse competition:
  weak incumbents → high score).
- **Relevance** — match between the keyword and this video's topic/chapter.
- **CompetitorEvidence** — proven use of the keyword (or close variants) by successful
  competitor videos.
- **ChannelFit** — fit with *this* channel's niche/audience/history. **Per-channel**: the
  same keyword can score differently on a different channel.
- Each scored keyword stores its **evidence record** (component values + raw signals) and a
  **confidence** (how much/ how fresh the evidence is).

### Score bands

| VS        | Band        |
|-----------|-------------|
| 85–100    | Exceptional |
| 70–84     | High        |
| 55–69     | Good        |
| 40–54     | Moderate    |
| 25–39     | Weak        |
| 0–24      | Very weak   |

### Calibration targets (ordering only — never forced)

From Boss's vidIQ app data for this channel, our engine should reproduce roughly this
**ordering** on the Percentage topic (exact values will differ — see §8):

```
maths class (82) > percentage (71) > percentage tricks (62) > percentage formula (24)
```

Step 4's acceptance test checks ordering on the proven tag set, not exact equality.

---

## 3. Channel Config — GAGAN FAN CLUB 2.0

File: `config/channels/gagan_fan_club.json`

```json
{
  "channel_key": "gagan_fan_club",
  "channel_name": "GAGAN FAN CLUB 2.0",
  "channel_id": "TO_BE_CONFIRMED",
  "owner_account": "owner@example.com",
  "languages": ["Hindi", "Hinglish", "English"],
  "niche": "Competitive Exam Mathematics",
  "topic_keywords": ["Percentage", "Geometry", "Algebra", "Ratio",
                     "Profit and Loss", "Time and Work",
                     "SSC Maths", "Bank Maths", "Railway Maths"],
  "audience": ["SSC CGL", "SSC CHSL", "Bank Exams", "Railway Exams"],
  "automation": {
    "poll_interval_minutes": 5,
    "process_unlisted": true,
    "process_private": false,
    "auto_apply": false,
    "auto_publish": false,
    "require_approval_for_title_change": true
  },
  "seo": {
    "max_tag_characters": 500,
    "max_title_characters": 100,
    "max_description_bytes": 5000,
    "scoring_model": "VIRAL-SCORE-v1"
  }
}
```

Plus runtime fields in the real file: OAuth client-secrets path, per-channel token path
(under `config/`), database path. `channel_id` stays `TO_BE_CONFIRMED` until the OAuth
flow identifies the channel via `channels.list(mine=true)` — it is never typed from memory
and never guessed.

---

## 4. Approval Modes

| Mode | Name      | Behaviour |
|------|-----------|-----------|
| 1    | Supervised | Human approves **title + description + tags**, then the agent auto-applies. |
| 2    | Semi-auto  | Tags + description apply automatically; **title changes still need approval**. |
| 3    | Full auto  | Everything applies automatically — **only** for packs that pass the Quality Auditor. |

- **Start in Mode 1.** Promotion to Mode 2/3 is Boss's explicit decision after reviewed runs.
- **NEVER auto-change visibility.** `auto_publish` is always false in practice: an Unlisted
  video stays Unlisted; publishing is always Boss's own action.

---

## 5. Safety Rules (non-negotiable)

1. **Never lose an upload.** The moment a video is detected, a persistent job record exists
   in SQLite. Crashes/restarts resume from state, never from memory.
2. **Validate before every write.** The publisher asserts the token's channel ID equals the
   config `channel_id` **and** the target video ID equals the job's video ID. Any mismatch
   aborts the write.
3. **Never change visibility.** The publisher never touches `status.privacyStatus`.
   Additionally: the publisher reads the existing snippet first and preserves
   `categoryId`, language and all untouched fields (because `videos.update` overwrites
   omitted fields), and stores a rollback snapshot before writing.
4. **Baseline on first run.** Existing videos (164) are registered as known, **not**
   processed. Only videos appearing *after* the baseline create jobs.
5. **Per-channel tokens.** Each channel has its own OAuth token file. Tokens from other
   projects/channels (e.g. `~/.config/tg-yt-agent/`) are never reused.

---

## 6. Build Plan (ChatGPT's order — one step at a time, each verified)

| Step | Scope | Verification |
|------|-------|--------------|
| **1** | **Channel Manager + Upload Watcher** | Config loads/validates; watcher polls uploads playlist; first run baselines existing videos with zero jobs; a new video creates exactly one job; dedupe holds across polls. |
| 2 | Topic Detection + Research Foundation | Chapter/topic extracted from the channel's title format; research sources return candidate pools per topic. |
| 3 | Competitor Intelligence | Competitor videos for a topic found and their metadata harvested where the API allows. |
| 4 | VIRAL-SCORE Engine | Deterministic scoring + evidence records; calibration ordering test (maths class > percentage > percentage tricks > percentage formula). |
| 5 | SEO Generator + Auditor | Pack built within all limits; auditor blocks bad packs; sample pack approved by Boss. |
| 6 | Automatic Application | Approval policy enforced; publisher writes via Data API with snapshot + verification; Unlisted stays Unlisted. |
| 7 | End-to-End + Multi-Channel | One real upload flows DETECTED → VERIFIED in Mode 1; a second channel config runs the same code unchanged. |

---

## 7. Runtime Notes

- Small Linux VM, Python 3.12. Poll loop driven by cron (`--once` per run) or a long-lived
  loop using `poll_interval_minutes` from config.
- Gemini shim (127.0.0.1:18711) may assist the SEO Generator's drafting in Step 5 — never
  the scorer.

---

## 8. Honest Limits

- **No real YouTube search-volume data exists** (YouTube publishes none). Demand is
  inferred from public proxy signals, so **VS is an estimate — it is not vidIQ's score**
  and will not match vidIQ's numbers exactly. Only the *ordering* is calibrated.
- **Competitor tags are not always retrievable** via the API (a video's tags are only
  visible to its owner); competitor evidence may be partial and confidence reflects that.
- **Tags alone don't make a video viral.** Title, thumbnail, retention and topic demand
  dominate; this agent optimises metadata only.
- **API quotas apply.** Default 10,000 units/day: `videos.update` costs **50 units** per
  write; polling + a normal upload cadence is comfortable, but bulk backfill of old videos
  is a separate, throttled decision.
- Scores are only as good as their evidence; low-confidence scores are flagged, not hidden.

---

*Design v2 — ChatGPT-approved structure, relayed and filed by Muse on Boss's order,
2026-12-01. Build proceeds step by step; Step 1 (Channel Manager + Upload Watcher) is the
current step.*
