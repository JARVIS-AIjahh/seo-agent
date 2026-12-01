# Step 4 — VIRAL-SCORE Engine (run instructions)

Design: `DESIGN-CHATGPT-v2.md` (§1.5, §2, §6 Step 4, §8). Deterministic
Python scoring — no LLM, no randomness, **no invented data**: every
component is computed from stored evidence (Step 2 pool, Step 3
competitors, channel config, and a persisted channel tag census), and
every score carries the evidence summary it was computed from.

## Layout

```
agents/scoring.py        components, persistence, pipeline, CLI
database/viral_seo.db    same DB; new tables keyword_scores,
                         calibration_scores, channel_tag_stats,
                         channel_tag_stats_meta (Steps 1-3 intact)
tests/test_step4.py      credential-free unit tests (12)
```

## The formula (model VIRAL-SCORE-v1, DESIGN §2)

```
VS = 0.35*Demand + 0.25*CompetitionWeakness + 0.25*Relevance
   + 0.10*CompetitorEvidence + 0.05*ChannelFit        (all 0-100)
```

Bands: 85+ exceptional, 70+ high, 55+ good, 40+ moderate, 25+ weak,
0-24 very weak.

### Demand = 0.55 * AC + 0.45 * CW

- **AC (autocomplete strength in the pool)** =
  `min(100, 0.7*prefix_score + presence + related_bonus)`
  - `prefix_score` = 100 * (stored autocomplete+related suggestions
    **rooted at** the keyword — the raw suggestion equals the keyword
    or continues it at a word boundary — vs the pool maximum). The
    bare topic word roots the whole suggestion tree; a fragment like
    `percent` does not claim the `percentage ...` family.
  - `presence` = `30 * (1 - best_rank/15) * min(1, distinct_seeds/3)`
    when the keyword itself was returned as a suggestion. Seed
    breadth matters: being suggested for many different seed queries
    is stronger than a self-echo from its own seed.
  - `related_bonus` = 10 when related-search evidence exists.
- **CW (channel-wide proven demand)** = 100 * (own videos carrying
  the tag in the **tag census**) / (videos in the census). The census
  (`channel_tag_stats`) counts, per tag, on how many of the channel's
  own videos it is actually used — read once with the owner's
  read-only token (own tags are owner-visible, DESIGN §8) and
  persisted; scoring reads only the snapshot.

### CompetitionWeakness = 100 * exp(-incumbent_strength), gated

- Incumbents = the job's linked Step 3 competitors targeting the
  exact keyword: phrase match in the title, or exact tag.
  `strength = sum over title matches (0.5 + vel/field_max_vel)
             + sum over tag-only matches (0.15 + 0.3*vel/field_max_vel)`
  where velocities are views/day and `field_max_vel` is the topic
  field's maximum. Brutal head terms (12 high-velocity incumbents)
  crush the score to ~0; uncontested keywords keep ~100.
- **Honesty gate:** a keyword with no *direct* demand evidence of its
  own (no suggestion rows, no related rows, never tagged by the
  channel on this topic or channel-wide) has **unknown** competition,
  not an open field: its weakness is multiplied by 0.15. Derived
  signals (e.g. being a prefix of other keywords' suggestions) do not
  lift the gate.

### Relevance (keyword vs the job's detected topic)

exact topic = **100** · topic phrase contained = **80** · topic head
token present = **70** · otherwise graded channel-vocabulary overlap
= **25 + 35 * (matched tokens / keyword tokens)**, where tokens match
the config niche/audience vocabulary or the `class` format token
(exactly, or by a shared >= 4-char prefix, so `maths` ~ `mathematics`)
· no match = **5**.

### CompetitorEvidence = 100 * (0.6*title_share + 0.4*tag_share)

Share of the job's linked competitors using the keyword in the title
(of all linked) or as an exact tag (of those whose tags the API
returned). Tags are only counted when actually returned (DESIGN §8).

### ChannelFit = 0.7 * freq_part + 0.3 * config_fit  (per-channel)

`freq_part` = the channel's own same-topic tag frequency vs the
pool's maximum (its history); `config_fit` = share of the keyword's
tokens matching the config niche/audience vocabulary. The same
keyword scores differently on a different channel, as designed.

### Confidence = round(100 * (1 - exp(-n/8)), 1)

`n` = autocomplete rows + related rows + min(same-topic tag
frequency, 10) + competitor title matches + competitor tag matches +
min(census videos, 10). Zero evidence -> confidence 0, and such a
keyword cannot leave the very-weak band (the gate + zero demand see
to that) — low-evidence scores are flagged, never hidden (§8).

## Pipeline + calibration path

- `--run VIDEO_ID`: the job must be RESEARCHING (or already SCORING,
  which re-scores in place). It moves RESEARCHING -> SCORING and
  scores the job's whole Step 2 pool against its Step 3 competitors.
  The tag census is built automatically on first use (5 videos.list
  calls for 227 videos) and reused afterwards; `--refresh-stats`
  rebuilds it.
- `--score-keyword KW --topic T [--video VID]`: scores **any** keyword
  against a topic's stored evidence base (the given video's job, else
  the earliest job with that topic + pool). Pool membership is never
  fabricated — an absent keyword simply has no pool evidence, while
  competitor, census, relevance and fit signals still compute.
  Results persist in `calibration_scores`.

## Running it

```bash
cd ~/workspace/seo-agent

# score one job's pool (RESEARCHING -> SCORING)
./venv/bin/python -m agents.scoring --run VIDEO_ID

# inspect stored rankings (no API calls)
./venv/bin/python -m agents.scoring --show VIDEO_ID [--top N]

# calibration: score an arbitrary keyword against a topic base
./venv/bin/python -m agents.scoring --score-keyword "percentage formula" \
    --topic Percentage --video VIDEO_ID

# rebuild the channel tag census (API reads)
./venv/bin/python -m agents.scoring --stats

# tests (no credentials, no network)
./venv/bin/python -m unittest discover -s tests -v
```

Exit codes: `0` = ok, `2` = usage/config/state error.

## Calibration (DESIGN §2 acceptance)

Target ordering from Boss's vidIQ app data (values are vidIQ's; only
the **ordering** is ours to reproduce):

```
maths class (82) > percentage (71) > percentage tricks (62)
                 > percentage formula (24)
```

**Automated test** (`test_calibration_ordering`, fixture evidence
mirroring the design's pattern — 'maths class' as a channel-wide
staple, 'percentage' rooting the suggestion tree under brutal
incumbents, 'percentage tricks' suggested with one incumbent,
'percentage formula' evidenceless): full ordering reproduced,
'percentage formula' in the very-weak band.

**Live run** (2026-12-01, evidence base = the unlisted test video
`0WY_K69fMao`, topic Percentage, per Boss's unlisted-only rule):

| keyword | VS | band | conf | D | W | R | E | F |
|---|---|---|---|---|---|---|---|---|
| percentage | **53.23** | moderate | 99.1 | 56.3 | 0.0 | 100 | 50.1 | 70.0 |
| maths class | **50.97** | moderate | 91.8 | 17.4 | 100 | 60 | 0.0 | 97.3 |
| percentage tricks | **44.14** | moderate | 95.0 | 25.1 | 44.3 | 80 | 7.7 | 70.0 |
| percentage formula | **23.41** | **very weak** | 11.8 | 0.2 | 12.4 (gated) | 80 | 2.4 | 0.0 |

Three of four positions match, and 'percentage formula' lands last
in the very-weak band via the calibration path, as required. The one
deviation: **'maths class' and 'percentage' are swapped** (2.26
points apart). The reason is evidentiary, not formulaic — every
demand signal measurable from free sources puts 'percentage' at or
above 'maths class' on this channel:

- the suggestion tree is rooted at 'percentage' (187 stored
  suggestions; a live suggest probe fans out to 98 depth-2 variants
  vs 85 for 'maths class');
- the tag census is a tie (percentage on 90/227 videos, maths class
  on 88/227 — Boss's bulk tag set reached ~90 videos, so 'maths
  class' is *not* the channel-wide staple the design assumed);
- 'maths class' wins only where the evidence says it should:
  zero incumbents (Weakness 100 vs 0) and channel fit (97.3).

vidIQ's 82 for 'maths class' rests on its proprietary global
search-volume data, which DESIGN §8 states does not exist in any
free source ("VS is an estimate — it is not vidIQ's score"). The
engine reports what the stored evidence supports rather than forcing
the ordering with a keyword-specific adjustment.

## Verified live (2026-12-01)

- Census built via API: **181 distinct tags across 227 videos**
  (~5 quota units).
- `--run 0WY_K69fMao` (unlisted test video): job RESEARCHING ->
  **SCORING**, **253 keywords scored** against 20 linked competitors.
  Top of the pool: `ssc maths` 59.78, `railway maths` 58.96,
  `bank exams` 58.89, `maths for competitive exams` 56.53,
  `percentage one shot` 56.29, `percentage` 53.23 (#7).
- Calibration path run for all four reference keywords (table above);
  'percentage formula' correctly reported `in_pool = false`.
- All **60 unit tests pass** (15 Step 1 + 18 Step 2 + 15 Step 3 +
  12 Step 4): determinism, component bounds, band boundaries,
  calibration ordering on fixtures, zero-evidence honesty
  (low score + zero confidence), gate behaviour, pipeline state
  wiring, calibration-path persistence.
