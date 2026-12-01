# Step 5 — SEO Generator + Quality Auditor (run instructions)

Design: `DESIGN-CHATGPT-v2.md` (§1.6, §1.7, §4 Mode 1, §6 Step 5).
Deterministic templates — no LLM in the pack path (§7 allows the
Gemini shim to *assist drafting*; the template output below is fully
deterministic and auditable, so no shim is used). Nothing is written
to YouTube in this step; a passing pack parks the job at
**APPROVAL_PENDING** for Boss's Mode 1 approval. Step 6 applies.

## Layout

```
agents/generator.py      generator, auditor, persistence, pipeline, CLI
database/viral_seo.db    same DB; new tables seo_packs, pack_audits
                         (Steps 1-4 tables intact — 227 videos verified)
tests/test_step5.py      credential-free unit tests (26)
```

## The Generator (§1.6)

Input: the job's Step 4 scored pool (`keyword_scores`), its detected
topic (Step 2), the video's current title, and the video's existing
tags (read with the owner's read-only token; `--run` fetches them,
1 `videos.list` call).

**Title** (≤ `seo.max_title_characters` = 100, by construction):
keeps the channel identity `Class - N || <Chapter> By <Teacher>`
(parsed from the current title / Step 2's topic record) and improves
the tail — the traditional third segment only repeats the chapter
(`<Chapter> By <Teacher> Playlist`), so it is replaced by up to two
hook segments from the highest-scored keywords (VS ≥ 40) that add
information the title does not already carry. Display casing comes
from the config (`ssc` → `SSC`, topics/audience as written there).
If no keyword qualifies as a hook, the traditional segment is kept
verbatim.

**Description** (≤ `seo.max_description_bytes` = 5000 UTF-8 bytes,
by construction): hook line → "what you will learn" bullets (top-6
scored keywords) → exam usefulness (config audience) → topics-covered
line (top-10 keywords) → boilerplate (`seo.description_boilerplate`
from config when defined, else built from channel name + niche) →
hashtags (top tags + topic + teacher, max 5). If a pack ever exceeds
the byte budget, sections are shed deterministically (bullets from
the end, then the topics line, then boilerplate, then a hard fit).

**Tags** (≤ `seo.max_tag_characters` = 500, counted the way
YouTube actually counts: every tag containing a space is wrapped
in quotes, **+2 chars each**, plus one comma per join — the raw
comma-joined length UNDERSTATES the real count; Step 6's first
live apply proved it, see the correction note below): the exact
topic tag first when pooled; then the
pool in VIRAL-SCORE order (VS desc, confidence desc, keyword);
**very-weak keywords (VS < 25) are never proposed**; then the video's
existing tags fill the remaining budget in their original order.
Packing keeps scanning past tags that don't fit, so shorter later
tags still fill the gaps — charged in the effective (quoted)
counting, the pack lands as close to 500 as the pool allows.
Two screens apply to every candidate (pool and legacy):

- malformed tags (empty, > 100 chars, containing `, < >`) are skipped;
- **floor-relevance tags are skipped**: a keyword can earn a mid
  VIRAL-SCORE from demand/fit signals while sharing no vocabulary
  with this video's topic (Step 4 relevance at its floor, 5). The
  first live run proved this is not theoretical — see below.

## The Quality Auditor (§1.7)

Independent of the generator: it re-checks the pack artifact from
scratch and never trusts recorded metrics. **Any finding fails the
pack** and blocks it — the job stays in VALIDATING and can never
reach APPROVAL_PENDING. Checks:

| code | catches |
|---|---|
| `empty_title` / `empty_description` / `no_tags` | missing pack parts |
| `title_too_long` | title > config limit (recomputed) |
| `description_too_long` | description > config byte limit (UTF-8) |
| `tags_too_long` | tags > 500 by YouTube's count (comma-joined length + 2 per space-containing tag); the finding records both counts |
| `duplicate_tag` | same tag twice (case-insensitive) |
| `invalid_tag` | empty / > 100 chars / forbidden character |
| `invented_tag` | tag traces to **neither** the job's scored pool **nor** the video's existing tags |
| `competitor_channel_tag` | tag equals/contains a Step 3 competitor channel name (own channel + teacher whitelisted) |
| `irrelevant_tag` | Step 4 relevance at the floor vs the detected topic (teacher whitelisted) |
| `tag_equals_title` / `title_repetition` | tag identical to the whole title; a title segment repeated verbatim; topic phrase ≥ 3× in the title |
| `description_stuffing` | a tag phrase > 10× in the description, or repeated back-to-back |
| `keyword_missing_title` / `_description` / `_tags` | the §1.7 self-check: the topic must appear in all three |

Generator and Auditor share ONE relevance definition (Step 4's
`_relevance`, teacher-augmented context), so they cannot disagree;
the Auditor still re-derives everything from the artifact, which is
what makes pack-level tampering detectable (the injection tests).

## Pipeline + states

```
SCORING -> GENERATING -> VALIDATING -> APPROVAL_PENDING (audit pass)
                                    \-> stays VALIDATING (audit fail, blocked)
```

Re-running a VALIDATING job whose latest audit failed regenerates
the pack in place (the repair path — used by the live run below).
Re-running past APPROVAL_PENDING is refused. Packs are replaced per
job, never piled up; every audit verdict is persisted in
`pack_audits`.

## Running it

```bash
cd ~/workspace/seo-agent

# generate + audit one SCORING job (fetches existing tags via API)
./venv/bin/python -m agents.generator --run VIDEO_ID

# inspect the stored pack + latest audit (no API calls)
./venv/bin/python -m agents.generator --show VIDEO_ID

# tests (no credentials, no network)
./venv/bin/python -m unittest discover -s tests -v
```

Exit codes: `0` = audit passed, `1` = audit failed (blocked),
`2` = usage/config/state error.

## Tests — 86/86 PASS (60 previous + 26 new)

Generator: packing never exceeds 500 and fills > 400 with a large
pool; tight-budget priority (highest VS wins); very-weak never
proposed even with budget left; topic tag always first; legacy tags
only fill + dedupe; malformed pool tags skipped; floor-relevance
screen (`xat`/`4k` case); title format preserved + hooks; title
fallback to the traditional segment; description within bytes even
with a 12 KB config boilerplate.

Auditor injections (each caught with its specific finding): an
over-limit tag set of traceable keywords → `tags_too_long`; a
competitor channel name (`dear sir`) as a tag →
`competitor_channel_tag`; an off-topic high-score keyword
(`cooking recipes`, added to the pool so traceability stays silent)
→ `irrelevant_tag`; an invented tag → `invented_tag`; a duplicated
tag → `duplicate_tag`; a 132-char title → `title_too_long`; a
~10 KB description → `description_too_long`; a stuffed description
→ `description_stuffing`; a pack missing the topic →
`keyword_missing_*`. The clean generated pack passes with zero
findings, and every one of its tags traces to pool ∪ existing.

Pipeline: passing run walks GENERATING → VALIDATING →
APPROVAL_PENDING (job_events asserted in order) with pack + verdict
persisted; a topical-but-competitor-named keyword
(`maths concept king`, VS 95 — passes the relevance screen, proposed
by the generator) is caught by the Auditor and the job blocks in
VALIDATING with pack status `audit_failed`; wrong-state and
unscored jobs are refused.

## Verified live (2026-12-01) — unlisted test video `0WY_K69fMao`

Boss's rule: live tests use Unlisted videos only. This video's own
tags are empty; topic is the Step 2 human override `Percentage`;
its job was in SCORING with the 253-keyword scored pool.

**First run** — pack built (28 tags, 499 chars) but the audit
**FAILED** on two tags the generator had packed as final filler:
`xat` and `4k`. Both sit in the channel's historical tag set (the
vidIQ-era bulk tags) and reached mid VIRAL-SCOREs on demand/fit
signals, but share no vocabulary with Percentage. The Auditor's
relevance check caught exactly what it exists to catch. Fix: the
generator now applies the same floor-relevance screen when packing
(recorded as `skipped_irrelevant` in the pack detail) — the Auditor
itself was not weakened.

**Second run** (repair path, job was in VALIDATING) — **PASS**:

- Title (40 chars): `Percentage || SSC Maths || Railway Maths`
  (this test video has no class format to preserve; for a real
  class video the `Class - N || <Chapter> By Gagan Pratap` head is
  kept and hooks replace the duplicated tail segment)
- Tags: **27 tags, exactly 500/500 chars comma-joined** (but 552
  by YouTube's real count — see the correction note below) —
  `percentage` first,
  then the pool in score order (`ssc maths`, `railway maths`,
  `bank exams`, …, `percentage class 8 pw`, `ssc cgl`); `xat`/`4k`
  screened out
- Description: 695 bytes, all sections present
- Audit: **PASS**, zero findings → job `APPROVAL_PENDING`
  (Mode 1: Boss approves before Step 6 ever applies anything)

Both audit verdicts (the fail and the pass) are persisted in
`pack_audits` — the failure is part of the record, not erased.

**Correction (Step 6 live apply, 2026-12-01):** the "500/500"
above was the raw comma-joined length. YouTube's API counts a
tag containing spaces as quoted (+2 chars), so pack #1's real
length was **552** and the first live `videos.update` was
rejected: HTTP 400 "invalid video keywords". The generator now
packs against the effective count (`effective_tag_chars`) and
the Auditor validates with the same rule, recording both counts
in the `tags_too_long` finding. Regression tests: a pack at
joined ≤ 500 but effective > 500 fails the audit, and generator
output always satisfies effective ≤ 500.

## Honest notes

- Some pooled also-ran keywords are weak fits a human might prune
  (`percentage class 8 pw`, `percentage bank exam tamil`) — they are
  traceable, on-topic by the shared relevance definition, and were
  genuinely suggested/tagged for this topic; the pack surfaces them
  rather than hiding them, and Mode 1 approval is where Boss can
  strike any of them.
- The description's "what you will learn" is a keyword footprint,
  not a lesson summary — the agent has no transcript access in this
  design, and inventing chapter content would break the
  no-invented-data rule the earlier steps run on.
