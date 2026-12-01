"""SEO Generator + Quality Auditor (BUILD STEP 5).

Implements DESIGN-CHATGPT-v2.md §1.6 / §1.7 / §6 Step 5:

  * **Generator** — builds one SEO pack per job from its Step 4 scored
    pool (``keyword_scores``): a title that keeps the channel's
    ``Class - N || <Chapter> By <Teacher>`` identity and replaces the
    duplicated trailing segment with scored keyword hooks, a structured
    description (hook, what-you-learn, exam usefulness, topics covered,
    boilerplate, hashtags), and a tag set packed into the config's
    500-character budget — highest VIRAL-SCORE first, very-weak
    keywords never proposed, the topic tag always included when the
    pool has it. Every proposed tag comes from the job's scored pool
    or the video's own existing tags; nothing is invented.
  * **Quality Auditor** — an independent gate that re-checks the pack
    artifact from scratch (it never trusts the generator's recorded
    metrics): title/description/tag limits from config, duplicate or
    malformed tags, **traceability** (every tag must trace to the
    job's scored pool or the video's existing tags), **relevance**
    (Step 4's deterministic relevance vs the detected topic, with the
    teacher's name whitelisted), **competitor channel names** used as
    tags (from Step 3's stored competitors), title/description
    stuffing, and the design's keyword-presence self-check (topic in
    title + description + tags). A failed audit BLOCKS the pack: the
    job stays in VALIDATING and can never reach APPROVAL_PENDING.

Pipeline wiring (DESIGN §1.3): SCORING -> GENERATING -> VALIDATING,
then VALIDATING -> APPROVAL_PENDING only when the audit passes
(Mode 1 supervised, DESIGN §4 — a human approves there; Step 6
applies). This module NEVER writes to YouTube and never touches
visibility.

CLI:
  python -m agents.generator --run VIDEO_ID [--channel KEY]
  python -m agents.generator --show VIDEO_ID [--channel KEY]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

try:  # package import (python -m agents.generator)
    from .channel_manager import ChannelManager, ConfigError
    from .competitors import CompetitorStore
    from .research import RequestsTagClient, ResearchStore
    from .scoring import KeywordSignals, ScoreContext, ScoringStore
    from .scoring import _config_tokens, _relevance
    from .topic_detector import parse_title_format
    from .upload_watcher import (
        AuthRequiredError,
        AuthSetupError,
        StateTransitionError,
        VideoRegistry,
        build_credentials,
    )
except ImportError:  # direct script execution
    from channel_manager import ChannelManager, ConfigError  # type: ignore
    from competitors import CompetitorStore  # type: ignore
    from research import RequestsTagClient, ResearchStore  # type: ignore
    from scoring import KeywordSignals, ScoreContext, ScoringStore  # type: ignore
    from scoring import _config_tokens, _relevance  # type: ignore
    from topic_detector import parse_title_format  # type: ignore
    from upload_watcher import (  # type: ignore
        AuthRequiredError,
        AuthSetupError,
        StateTransitionError,
        VideoRegistry,
        build_credentials,
    )


class Step5Error(RuntimeError):
    """A Step 5 run cannot proceed (job in wrong state, no scores...)."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


# Tag eligibility by VIRAL-SCORE band (DESIGN §2): the generator only
# proposes keywords the scorer rated at least "weak"; "very weak"
# keywords are never proposed, however much budget is left.
MIN_TAG_VS = 25.0
# The title hook is prime space: only "moderate" or better keywords.
MIN_HOOK_VS = 40.0
# A single YouTube tag may not exceed 100 characters.
MAX_SINGLE_TAG_CHARS = 100
# Characters YouTube rejects inside a tag (a comma would also break
# the comma-joined character accounting).
INVALID_TAG_CHARS = (",", "<", ">")
# A tag phrase repeated more often than this in the description is
# keyword stuffing, not writing. (A natural description mentions the
# topic in the hook, the bullets, the topics line and a hashtag —
# roughly 8 times — so the line is drawn well above that, and a
# back-to-back repetition pattern is flagged at any count.)
MAX_DESCRIPTION_TAG_REPEATS = 10


# ---------------------------------------------------------------------------
# Display casing — config phrases define the canonical casing
# ---------------------------------------------------------------------------

_STOPWORDS = {"for", "and", "of", "in", "by", "ka", "ke", "ki", "se",
              "the", "a", "an", "to"}


def _casing_map(cfg: dict[str, Any],
                teacher: Optional[str] = None) -> dict[str, str]:
    """token (lower) -> preferred display casing, from config phrases
    (topics, audience, niche, channel name) and the teacher's name."""
    phrases: list[str] = []
    phrases += list(cfg.get("topic_keywords") or [])
    phrases += list(cfg.get("audience") or [])
    phrases += [cfg.get("niche") or "", cfg.get("channel_name") or ""]
    if teacher:
        phrases.append(teacher)
    casing: dict[str, str] = {}
    for phrase in phrases:
        for token in re.split(r"[^A-Za-z0-9&]+", phrase or ""):
            if token:
                casing.setdefault(token.lower(), token)
    return casing


def display_case(keyword_norm: str, casing: dict[str, str]) -> str:
    """Human-facing form of a keyword: config casing where known
    ('ssc' -> 'SSC'), stopwords lowercase mid-phrase, else Capitalized."""
    out: list[str] = []
    for i, token in enumerate(keyword_norm.split(" ")):
        if token in casing:
            out.append(casing[token])
        elif i > 0 and token in _STOPWORDS:
            out.append(token)
        else:
            out.append(token[:1].upper() + token[1:])
    return " ".join(out)


def _hashtag(keyword_norm: str, casing: dict[str, str]) -> str:
    words = display_case(keyword_norm, casing).split(" ")
    return "#" + "".join(re.sub(r"[^A-Za-z0-9]", "", w) for w in words)


# ---------------------------------------------------------------------------
# The pack
# ---------------------------------------------------------------------------

def joined_tag_chars(tags: list[str]) -> int:
    """Raw comma-joined length of the tag list."""
    return len(",".join(tags))


def tag_quote_overhead(tag: str) -> int:
    """Extra chars YouTube's counter charges for one tag: a tag
    containing a space is wrapped in quotes (+2)."""
    return 2 if " " in tag else 0


def effective_tag_chars(tags: list[str]) -> int:
    """YouTube's REAL tag-budget count — the one the API enforces.

    Every tag containing a space is wrapped in quotes (+2 chars
    each), plus one comma per join. This is NOT the raw comma-joined
    length: Step 6's first live apply proved the difference — pack
    #1 had joined 500 but effective 552 and YouTube rejected it with
    HTTP 400 "invalid video keywords". All packing and auditing must
    use this count against the 500 budget.
    """
    if not tags:
        return 0
    return (sum(len(t) + tag_quote_overhead(t) for t in tags)
            + len(tags) - 1)


@dataclass
class SeoPack:
    title: str
    description: str
    tags: list[str]

    @property
    def tag_chars(self) -> int:
        """Raw comma-joined length. Kept for reporting/back-compat —
        the budget YouTube actually enforces is tag_chars_effective."""
        return joined_tag_chars(self.tags)

    @property
    def tag_chars_effective(self) -> int:
        """Length by YouTube's real counting (space-containing tags
        are quoted, +2 each) — must stay within the 500 budget."""
        return effective_tag_chars(self.tags)

    @property
    def title_chars(self) -> int:
        return len(self.title)

    @property
    def description_bytes(self) -> int:
        return len(self.description.encode("utf-8"))

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "description": self.description,
                "tags": list(self.tags)}


# ---------------------------------------------------------------------------
# Generator (DESIGN §1.6)
# ---------------------------------------------------------------------------

def _sorted_scores(scores: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministic pack order: VS desc, confidence desc, keyword."""
    return sorted(scores,
                  key=lambda s: (-s["viral_score"], -s["confidence"],
                                 s["keyword_norm"]))


def _tag_ok(tag: str) -> bool:
    return (0 < len(tag) <= MAX_SINGLE_TAG_CHARS
            and not any(c in tag for c in INVALID_TAG_CHARS)
            and tag[-1].isalnum())


def _block_reason(keyword_norm: str, cfg: dict[str, Any],
                  teacher: Optional[str]) -> Optional[str]:
    """Hard exclusions shared by the Generator and the Auditor:
    the channel's tag_blocklist (known off-topic collisions, e.g. a
    game franchise that shares the topic's name — 'geometry dash'
    rides the topic token, so relevance alone cannot catch it) and
    a tag naming a teacher other than this channel's own."""
    for bad in cfg.get("tag_blocklist") or []:
        bad_norm = _norm(str(bad))
        if bad_norm and bad_norm in keyword_norm:
            return f"matches tag_blocklist entry {bad!r}"
    tokens = keyword_norm.split()
    if "sir" in tokens:
        teacher_tokens = (_norm(teacher) or "").split()
        if not any(t in tokens for t in teacher_tokens):
            return "names a teacher other than this channel's teacher"
    return None


def _relevance_context(topic: str, cfg: dict[str, Any],
                       teacher: Optional[str]) -> ScoreContext:
    """The shared relevance context: Step 4's deterministic relevance
    inputs, with the teacher's name added to the channel vocabulary
    (the teacher is on-topic by definition). Generator and Auditor
    use this one definition, so they can never disagree."""
    aug_cfg = dict(cfg)
    if teacher:
        aug_cfg["audience"] = list(cfg.get("audience") or []) + [teacher]
    return ScoreContext(topic=topic, cfg=aug_cfg)


def _is_irrelevant(keyword_norm: str, rel_ctx: ScoreContext) -> bool:
    """True when Step 4 relevance is at its floor (5 = no token of
    the keyword matches the topic or the channel vocabulary at all)."""
    sig = KeywordSignals(keyword=keyword_norm, keyword_norm=keyword_norm)
    return _relevance(sig, rel_ctx) <= 5.0


def select_tags(scores: list[dict[str, Any]], existing_tags: list[str],
                topic: str, max_chars: int,
                rel_ctx: Optional[ScoreContext] = None,
                cfg: Optional[dict[str, Any]] = None,
                teacher: Optional[str] = None
                ) -> tuple[list[str], dict]:
    """Pack the tag budget: scored pool first (VS order), then the
    video's existing tags fill what is left. Returns (tags, detail).

    Rules: very-weak keywords (VS < 25) are never proposed; the exact
    topic tag, when pooled, is always taken first (the auditor's
    keyword-presence check needs the topic represented in tags);
    duplicates (case-insensitive) and malformed tags are skipped;
    when ``rel_ctx`` is given, floor-relevance tags are skipped too
    (a keyword can earn a mid VIRAL-SCORE from demand/fit signals
    while sharing no vocabulary with this video's topic — the live
    Percentage pool contained 'xat' and '4k' exactly like that, and
    the Auditor would reject a pack containing them); packing is
    greedy in priority order but keeps scanning — a tag that does
    not fit does not stop shorter later tags from filling the
    remaining budget, so the total lands as close to the limit as
    the pool allows without ever exceeding it. The budget is charged
    in YouTube's real counting (effective_tag_chars): a tag with a
    space costs +2 for the quotes YouTube wraps it in.
    """
    detail: dict[str, Any] = {"from_pool": 0, "from_existing": 0,
                              "skipped_very_weak": 0, "skipped_unfit": 0,
                              "skipped_irrelevant": 0, "skipped_blocked": 0}
    chosen: list[str] = []
    used: set[str] = set()
    total = 0

    def _try(tag: str) -> bool:
        nonlocal total
        tag = re.sub(r"\s+", " ", tag or "").strip()
        norm = _norm(tag)
        if not norm or norm in used or not _tag_ok(tag):
            return False
        if rel_ctx is not None and _is_irrelevant(norm, rel_ctx):
            detail["skipped_irrelevant"] += 1
            return False
        if cfg is not None and _block_reason(norm, cfg, teacher):
            detail["skipped_blocked"] += 1
            return False
        # YouTube's real counting: the tag, +2 when it contains a
        # space (it gets quoted), +1 for the joining comma.
        cost = (len(tag) + tag_quote_overhead(tag)
                + (1 if chosen else 0))
        if total + cost > max_chars:
            detail["skipped_unfit"] += 1
            return False
        chosen.append(tag)
        used.add(norm)
        total += cost
        return True

    ordered = _sorted_scores(scores)
    topic_norm = _norm(topic)
    for rec in ordered:  # the topic tag first, when pooled
        if rec["keyword_norm"] == topic_norm:
            if _try(rec["keyword"]):
                detail["from_pool"] += 1
            break
    # Channel core tags next: the channel's proven generic tags
    # (config core_tags) get budget priority over long-tail pool
    # phrases. They still obey every rule — pool membership, the
    # VS floor, relevance, blocklist, budget — core status only
    # changes the order they are tried in. (Live lesson, Geometry
    # Class 26: a budget filled with low-volume long-tail phrases
    # squeezed out the channel's biggest tags entirely.)
    core_norms: set[str] = set()
    if cfg is not None:
        core_norms = {_norm(str(t)) for t in cfg.get("core_tags") or []}
    if core_norms:
        detail["from_core"] = 0
        for rec in ordered:
            if rec["keyword_norm"] not in core_norms:
                continue
            if rec["viral_score"] < MIN_TAG_VS:
                detail["skipped_very_weak"] += 1
                continue
            if _try(rec["keyword"]):
                detail["from_pool"] += 1
                detail["from_core"] += 1
    for rec in ordered:
        if rec["viral_score"] < MIN_TAG_VS:
            detail["skipped_very_weak"] += 1
            continue
        if _try(rec["keyword"]):
            detail["from_pool"] += 1
    if core_norms:  # core legacy tags fill before other legacy tags
        existing_tags = sorted(
            existing_tags,
            key=lambda t: 0 if _norm(t) in core_norms else 1)
    for tag in existing_tags:  # legacy tags fill the remaining budget
        if _try(tag):
            detail["from_existing"] += 1
    detail["tag_chars"] = joined_tag_chars(chosen)
    detail["tag_chars_effective"] = total
    return chosen, detail


def build_title(current_title: Optional[str], topic_row: Optional[dict],
                topic: str, scores: list[dict[str, Any]],
                cfg: dict[str, Any]) -> str:
    """Proposed title, <= max_title_characters by construction.

    Keeps the channel identity — ``Class - N || <Chapter> By
    <Teacher>`` — and improves the tail: the traditional third
    segment merely repeats the chapter (``<Chapter> By <Teacher>
    Playlist``), so it is replaced by up to two hook segments taken
    from the highest-scored keywords that add new information. When
    no keyword qualifies as a hook, the traditional segment is kept.
    """
    max_title = int(cfg["seo"]["max_title_characters"])
    fmt = parse_title_format(current_title)
    class_number = (topic_row or {}).get("class_number") or fmt.class_number
    teacher = (topic_row or {}).get("teacher") or fmt.teacher
    casing = _casing_map(cfg, teacher)

    segments: list[str] = []
    if class_number:
        segments.append(f"Class - {class_number}")
    segments.append(f"{topic} By {teacher}" if teacher else topic)
    base = " || ".join(segments)
    base_norm = _norm(base)

    hooks: list[str] = []
    for rec in _sorted_scores(scores):
        if len(hooks) >= 2 or rec["viral_score"] < MIN_HOOK_VS:
            continue
        if rec["keyword_norm"] == _norm(topic) or rec["keyword_norm"] in base_norm:
            continue  # adds nothing the title does not already say
        candidate = " || ".join(segments + hooks
                                + [display_case(rec["keyword_norm"], casing)])
        if len(candidate) <= max_title:
            hooks.append(display_case(rec["keyword_norm"], casing))
    title = " || ".join(segments + hooks)
    if not hooks and teacher:
        traditional = f"{base} || {topic} By {teacher} Playlist"
        if len(traditional) <= max_title:
            title = traditional
    if len(title) > max_title:  # pathological topic/teacher length
        title = title[:max_title].rsplit(" ", 1)[0].strip()
    return title


def build_description(topic_row: Optional[dict], topic: str,
                      scores: list[dict[str, Any]], tags: list[str],
                      cfg: dict[str, Any]) -> str:
    """Structured description, <= max_description_bytes by construction.

    Sections (DESIGN §1.6): hook line, what-you-learn bullets from the
    top-scored keywords, exam usefulness from the config audience,
    a natural topics-covered line, channel boilerplate (config
    ``seo.description_boilerplate`` when defined, else built from the
    channel name/niche), and hashtags from the top tags. If the pack
    ever exceeds the byte budget, sections are shed deterministically
    (bullets from the end, then the topics line, then boilerplate).
    """
    max_bytes = int(cfg["seo"]["max_description_bytes"])
    teacher = (topic_row or {}).get("teacher")
    casing = _casing_map(cfg, teacher)
    audience = [a for a in (cfg.get("audience") or []) if a]
    ordered = _sorted_scores(scores)

    hook = (f"📚 {topic} — complete class"
            + (f" by {teacher}" if teacher else "")
            + " for competitive exams. Concepts, shortcut tricks and"
              " exam-level questions, explained step by step in Hindi.")
    # Bullets and the topics line come from the pack's FINAL tags —
    # never from raw scores: the raw pool contains high-scoring junk
    # the tag selector correctly rejects (e.g. "geometry dash" rode
    # the topic token to a high relevance score), and the description
    # must not advertise what the tags refused to carry.
    bullets = [display_case(_norm(t), casing) for t in tags[:6]]
    topics_line = ("🔑 Topics covered: "
                   + ", ".join(tags[:10])
                   if tags else "")
    boilerplate = (cfg.get("seo", {}).get("description_boilerplate")
                   or (f"Subscribe to {cfg.get('channel_name')} for daily "
                       f"{cfg.get('niche')} classes"
                       + (f" by {teacher}." if teacher else ".")))
    hashtags: list[str] = []
    for tag in tags[:3] + [topic] + ([teacher] if teacher else []):
        tag_norm = _norm(tag)
        if tag_norm:
            ht = _hashtag(tag_norm, casing)
            if ht not in hashtags:
                hashtags.append(ht)
        if len(hashtags) >= 5:
            break

    def _assemble(bullets_: list[str], topics_: str,
                  boilerplate_: str) -> str:
        parts = [hook, ""]
        if bullets_:
            parts.append("✅ Is class me aap seekhenge:")
            parts += [f"• {b}" for b in bullets_]
            parts.append("")
        if audience:
            parts.append("📌 Ye class in exams ke liye useful hai: "
                         + ", ".join(audience))
            parts.append("")
        if topics_:
            parts.append(topics_)
            parts.append("")
        if boilerplate_:
            parts.append(boilerplate_)
            parts.append("")
        if hashtags:
            parts.append(" ".join(hashtags))
        return "\n".join(parts).strip()

    text = _assemble(bullets, topics_line, boilerplate)
    while len(text.encode("utf-8")) > max_bytes and bullets:
        bullets = bullets[:-1]
        text = _assemble(bullets, topics_line, boilerplate)
    if len(text.encode("utf-8")) > max_bytes:
        text = _assemble(bullets, "", boilerplate)
    if len(text.encode("utf-8")) > max_bytes:
        text = _assemble(bullets, "", "")
    if len(text.encode("utf-8")) > max_bytes:  # last resort: hard fit
        text = text.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    return text


class SeoGenerator:
    """Builds the pack for one job from its scored pool."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg

    def generate(self, video: dict[str, Any], topic_row: Optional[dict],
                 topic: str, scores: list[dict[str, Any]],
                 existing_tags: list[str]) -> tuple[SeoPack, dict]:
        max_tag_chars = int(self.cfg["seo"]["max_tag_characters"])
        teacher = (topic_row or {}).get("teacher") \
            or parse_title_format(video.get("title")).teacher
        rel_ctx = _relevance_context(topic, self.cfg, teacher)
        tags, tag_detail = select_tags(scores, existing_tags, topic,
                                       max_tag_chars, rel_ctx=rel_ctx,
                                       cfg=self.cfg, teacher=teacher)
        title = build_title(video.get("title"), topic_row, topic,
                            scores, self.cfg)
        description = build_description(topic_row, topic, scores, tags,
                                        self.cfg)
        pack = SeoPack(title=title, description=description, tags=tags)
        detail = {"tag_selection": tag_detail,
                  "pool_size": len(scores),
                  "existing_tags_available": len(existing_tags)}
        return pack, detail


# ---------------------------------------------------------------------------
# Quality Auditor (DESIGN §1.7) — independent of the generator
# ---------------------------------------------------------------------------

@dataclass
class AuditContext:
    topic: str
    cfg: dict[str, Any]
    pool_norms: set[str]                 # this job's scored keywords
    existing_norms: set[str]             # the video's current tags
    competitor_names: set[str]           # Step 3 competitor channel names
    teacher: Optional[str] = None


@dataclass
class Finding:
    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


@dataclass
class AuditResult:
    verdict: str                         # "pass" | "fail"
    findings: list[Finding] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"

    def codes(self) -> list[str]:
        return [f.code for f in self.findings]

    def to_dict(self) -> dict[str, Any]:
        return {"verdict": self.verdict,
                "findings": [f.to_dict() for f in self.findings]}


class PackAuditor:
    """Re-checks a pack artifact from scratch. Every check is an
    error: any finding fails the pack and blocks approval."""

    def audit(self, pack: SeoPack, ctx: AuditContext) -> AuditResult:
        seo = ctx.cfg["seo"]
        max_tag_chars = int(seo["max_tag_characters"])
        max_title = int(seo["max_title_characters"])
        max_desc = int(seo["max_description_bytes"])
        findings: list[Finding] = []
        add = lambda code, msg: findings.append(Finding(code, msg))

        title = pack.title or ""
        description = pack.description or ""
        tags = list(pack.tags or [])

        # -- presence ------------------------------------------------------
        if not title.strip():
            add("empty_title", "the pack has no title")
        if not description.strip():
            add("empty_description", "the pack has no description")
        if not tags:
            add("no_tags", "the pack has no tags")

        # -- hard limits (recomputed, never trusted from the pack) ---------
        if len(title) > max_title:
            add("title_too_long",
                f"title is {len(title)} chars > limit {max_title}")
        desc_bytes = len(description.encode("utf-8"))
        if desc_bytes > max_desc:
            add("description_too_long",
                f"description is {desc_bytes} bytes > limit {max_desc}")
        tag_chars = joined_tag_chars(tags)
        tag_chars_eff = effective_tag_chars(tags)
        if tag_chars_eff > max_tag_chars:
            add("tags_too_long",
                f"tags total {tag_chars_eff} chars by YouTube's count "
                f"(comma-joined {tag_chars}; tags containing spaces "
                f"are quoted, +2 each) > limit {max_tag_chars}")

        # -- tag hygiene -----------------------------------------------------
        seen: set[str] = set()
        for tag in tags:
            norm = _norm(tag)
            if norm in seen:
                add("duplicate_tag", f"tag repeated: {tag!r}")
            seen.add(norm)
            if not _tag_ok(tag):
                add("invalid_tag",
                    f"tag is empty, over {MAX_SINGLE_TAG_CHARS} chars, "
                    f"or contains a forbidden character: {tag!r}")

        # -- traceability: no invented tags ----------------------------------
        allowed = ctx.pool_norms | ctx.existing_norms
        for tag in tags:
            if _norm(tag) not in allowed:
                add("invented_tag",
                    f"tag traces to neither the scored pool nor the "
                    f"video's existing tags: {tag!r}")

        # -- competitor channel names are not our tags -----------------------
        own_names = {_norm(ctx.cfg.get("channel_name")),
                     _norm(ctx.teacher)} - {""}
        competitor_names = {n for n in ctx.competitor_names
                            if n and n not in own_names
                            and all(n not in own and own not in n
                                    for own in own_names)}
        for tag in tags:
            norm = _norm(tag)
            for name in sorted(competitor_names):
                # 'norm in name' alone is too weak for a one-word
                # generic tag ('maths' sits inside half the channel
                # names on YouTube); it only counts for multi-word
                # tags, where the tag really is a name fragment.
                if (norm == name or name in norm
                        or (norm in name and len(norm.split()) >= 2)):
                    add("competitor_channel_tag",
                        f"tag {tag!r} uses competitor channel name "
                        f"{name!r}")
                    break

        # -- hard exclusions: blocklist + another teacher's name ------------
        for tag in tags:
            reason = _block_reason(_norm(tag), ctx.cfg, ctx.teacher)
            if reason:
                add("blocked_tag",
                    f"tag {tag!r} is excluded: {reason}")
        description_l = description.lower()
        for term in (ctx.cfg.get("tag_blocklist") or []):
            if str(term).lower() in description_l:
                add("blocked_tag",
                    f"blocklisted term {term!r} appears in the "
                    "description")

        # -- relevance vs the detected topic ---------------------------------
        # Step 4's own deterministic relevance (the shared definition,
        # teacher whitelisted). A tag scoring the floor (5 = no token
        # match at all) does not belong in this video's pack.
        rel_ctx = _relevance_context(ctx.topic, ctx.cfg, ctx.teacher)
        for tag in tags:
            if _is_irrelevant(_norm(tag), rel_ctx):
                add("irrelevant_tag",
                    f"tag has no relevance to topic {ctx.topic!r}: "
                    f"{tag!r}")

        # -- title spam --------------------------------------------------------
        title_norm = _norm(title)
        if title_norm and title_norm in {_norm(t) for t in tags}:
            add("tag_equals_title",
                "a tag is identical to the whole title (spam pattern)")
        segments = [s for s in (_norm(p) for p in title.split("||")) if s]
        if len(segments) != len(set(segments)):
            add("title_repetition",
                "the title repeats a whole segment verbatim")
        topic_norm = _norm(ctx.topic)
        if topic_norm and title_norm.count(topic_norm) >= 3:
            add("title_repetition",
                f"the topic phrase appears "
                f"{title_norm.count(topic_norm)} times in the title")

        # -- description stuffing ----------------------------------------------
        desc_norm = _norm(description)
        for tag in tags:
            norm = _norm(tag)
            if len(norm) >= 5:
                count = desc_norm.count(norm)
                back_to_back = re.search(
                    re.escape(norm) + r"(?:\s+" + re.escape(norm) + r"){2,}",
                    desc_norm)
                if count > MAX_DESCRIPTION_TAG_REPEATS or back_to_back:
                    add("description_stuffing",
                        f"tag phrase {tag!r} appears {count} times in "
                        f"the description"
                        + (" (including back-to-back repetition)"
                           if back_to_back else ""))

        # -- keyword presence (DESIGN §1.7: the SEO self-check) -----------------
        if topic_norm:
            if topic_norm not in title_norm:
                add("keyword_missing_title",
                    f"topic {ctx.topic!r} does not appear in the title")
            if topic_norm not in desc_norm:
                add("keyword_missing_description",
                    f"topic {ctx.topic!r} does not appear in the "
                    f"description")
            if not any(topic_norm == _norm(t) or topic_norm in _norm(t)
                       for t in tags):
                add("keyword_missing_tags",
                    f"topic {ctx.topic!r} is not represented in the tags")

        return AuditResult(
            verdict="pass" if not findings else "fail", findings=findings)


# ---------------------------------------------------------------------------
# Persistence — Step 5 tables in the same SQLite DB (Steps 1-4 intact)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS seo_packs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL UNIQUE,
    channel_key TEXT NOT NULL,
    video_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    tags TEXT NOT NULL,
    tag_chars INTEGER NOT NULL,
    title_chars INTEGER NOT NULL,
    description_bytes INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'generated',
    detail TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pack_audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pack_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    channel_key TEXT NOT NULL,
    video_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    findings TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class GeneratorStore:
    """SQLite persistence for packs + audit verdicts."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def save_pack(self, job: dict[str, Any], topic: str, pack: SeoPack,
                  detail: dict[str, Any]) -> dict[str, Any]:
        """Replace the job's pack (regeneration refreshes, never piles)."""
        now = _utcnow()
        self.conn.execute(
            "INSERT INTO seo_packs (job_id, channel_key, video_id, topic,"
            " title, description, tags, tag_chars, title_chars,"
            " description_bytes, status, detail, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'generated', ?, ?, ?)"
            " ON CONFLICT(job_id) DO UPDATE SET topic=excluded.topic,"
            " title=excluded.title, description=excluded.description,"
            " tags=excluded.tags, tag_chars=excluded.tag_chars,"
            " title_chars=excluded.title_chars,"
            " description_bytes=excluded.description_bytes,"
            " status='generated', detail=excluded.detail,"
            " updated_at=excluded.updated_at",
            (job["job_id"], job["channel_key"], job["video_id"], topic,
             pack.title, pack.description,
             json.dumps(pack.tags, ensure_ascii=False), pack.tag_chars,
             pack.title_chars, pack.description_bytes,
             json.dumps(detail, ensure_ascii=False), now, now))
        self.conn.commit()
        return self.get_pack(job["channel_key"], job["video_id"])

    def set_pack_status(self, pack_id: int, status: str) -> None:
        self.conn.execute(
            "UPDATE seo_packs SET status = ?, updated_at = ? WHERE id = ?",
            (status, _utcnow(), pack_id))
        self.conn.commit()

    def get_pack(self, channel_key: str,
                 video_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM seo_packs WHERE channel_key = ? AND video_id = ?",
            (channel_key, video_id)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["tags"] = json.loads(out["tags"])
        out["detail"] = json.loads(out["detail"] or "{}")
        return out

    def save_audit(self, pack: dict[str, Any],
                   result: AuditResult) -> dict[str, Any]:
        cur = self.conn.execute(
            "INSERT INTO pack_audits (pack_id, job_id, channel_key,"
            " video_id, verdict, findings, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (pack["id"], pack["job_id"], pack["channel_key"],
             pack["video_id"], result.verdict,
             json.dumps([f.to_dict() for f in result.findings],
                        ensure_ascii=False), _utcnow()))
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM pack_audits WHERE id = ?",
                                (cur.lastrowid,)).fetchone()
        out = dict(row)
        out["findings"] = json.loads(out["findings"])
        return out

    def latest_audit(self, channel_key: str,
                     video_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM pack_audits WHERE channel_key = ?"
            " AND video_id = ? ORDER BY id DESC LIMIT 1",
            (channel_key, video_id)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["findings"] = json.loads(out["findings"])
        return out


# ---------------------------------------------------------------------------
# Pipeline — SCORING -> GENERATING -> VALIDATING -> APPROVAL_PENDING
# ---------------------------------------------------------------------------

_PAST_STEP5 = ("APPROVAL_PENDING", "APPLYING", "VERIFIED")


class Step5Pipeline:
    def __init__(self, cfg: dict[str, Any], registry: VideoRegistry,
                 research: ResearchStore, scoring: ScoringStore,
                 competitors: CompetitorStore,
                 store: GeneratorStore) -> None:
        self.cfg = cfg
        self.channel_key = cfg["channel_key"]
        self.registry = registry
        self.research = research
        self.scoring = scoring
        self.competitors = competitors
        self.store = store
        self.generator = SeoGenerator(cfg)
        self.auditor = PackAuditor()

    def _audit_context(self, video_id: str, topic: str,
                         topic_row: Optional[dict],
                         scores: list[dict[str, Any]],
                         existing_tags: list[str]) -> AuditContext:
        names: set[str] = set()
        for rec in self.competitors.list_job_evidence(self.channel_key,
                                                      video_id):
            if rec.get("channel_title"):
                names.add(_norm(rec["channel_title"]))
        if not names:
            for rec in self.competitors.list_topic_videos(
                    self.channel_key, topic):
                if rec.get("channel_title"):
                    names.add(_norm(rec["channel_title"]))
        teacher = (topic_row or {}).get("teacher") \
            or parse_title_format(
                (self.registry.get_video_record(self.channel_key, video_id)
                 or {}).get("title")).teacher
        return AuditContext(
            topic=topic, cfg=self.cfg,
            pool_norms={s["keyword_norm"] for s in scores},
            existing_norms={_norm(t) for t in existing_tags},
            competitor_names=names, teacher=teacher)

    def run(self, video_id: str,
            existing_tags: Optional[list[str]] = None) -> dict[str, Any]:
        existing_tags = list(existing_tags or [])
        job = self.registry.get_job(self.channel_key, video_id)
        if job is None:
            raise Step5Error(
                f"no job for video {video_id} on channel "
                f"{self.channel_key} — run Steps 1-2 first")
        state = job["state"]
        if state in _PAST_STEP5:
            raise Step5Error(
                f"job for {video_id} is already in state {state} "
                "(past Step 5) — refusing to rebuild its pack")
        if state not in ("SCORING", "GENERATING", "VALIDATING"):
            raise Step5Error(
                f"job for {video_id} is in state {state} — Step 5 runs "
                "on a SCORING job (run Steps 2-4 first)")
        if state == "VALIDATING":
            # Repair path only: a pack that already PASSED would have
            # moved the job to APPROVAL_PENDING, so a job still in
            # VALIDATING has a failed (or missing) audit — regenerating
            # in place is its way forward.
            latest = self.store.latest_audit(self.channel_key, video_id)
            if latest and latest["verdict"] == "pass":
                raise Step5Error(
                    f"job for {video_id} has a passing audit but is in "
                    "VALIDATING — inconsistent state, refusing to run")

        scores = self.scoring.list_scores(self.channel_key, video_id)
        if not scores:
            raise Step5Error(
                f"no scored keywords for video {video_id} — "
                "run Step 4 (agents.scoring --run) first")
        topic_row = self.research.get_topic(self.channel_key, video_id)
        if topic_row is None or not topic_row.get("topic"):
            raise Step5Error(
                f"no detected topic stored for video {video_id} — "
                "run Step 2 first")
        topic = topic_row["topic"]
        video = self.registry.get_video_record(self.channel_key, video_id)
        if video is None:
            raise Step5Error(f"video {video_id} is not in the registry")

        if state == "SCORING":
            job = self.registry.transition_job(
                self.channel_key, video_id, "GENERATING",
                note="step5: generating seo pack")
        pack, detail = self.generator.generate(
            video, topic_row, topic, scores, existing_tags)
        pack_row = self.store.save_pack(job, topic, pack, detail)
        if job["state"] == "GENERATING":
            job = self.registry.transition_job(
                self.channel_key, video_id, "VALIDATING",
                note="step5: auditing seo pack")

        ctx = self._audit_context(video_id, topic, topic_row, scores,
                                  existing_tags)
        result = self.auditor.audit(pack, ctx)
        audit_row = self.store.save_audit(pack_row, result)
        if result.passed:
            self.store.set_pack_status(pack_row["id"], "audit_passed")
            job = self.registry.transition_job(
                self.channel_key, video_id, "APPROVAL_PENDING",
                note="step5: audit passed — awaiting human approval "
                     "(Mode 1)")
            pack_status = "audit_passed"
        else:
            self.store.set_pack_status(pack_row["id"], "audit_failed")
            pack_status = "audit_failed"  # job stays in VALIDATING: blocked

        return {
            "video_id": video_id, "job_state": job["state"],
            "topic": topic, "pack_id": pack_row["id"],
            "pack_status": pack_status,
            "audit": result.to_dict(), "audit_id": audit_row["id"],
            "pack": pack.to_dict(),
            "tag_chars": pack.tag_chars,
            "tag_chars_effective": pack.tag_chars_effective,
            "title_chars": pack.title_chars,
            "description_bytes": pack.description_bytes,
        }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _fetch_existing_tags(cfg: dict[str, Any],
                         video_id: str) -> tuple[list[str], Optional[str]]:
    """The video's current tags via the owner's read-only token.
    Returns (tags, note) — note explains when the source is off."""
    try:
        creds = build_credentials(cfg)
    except (AuthRequiredError, AuthSetupError) as exc:
        return [], f"existing-tags source disabled ({exc})"
    client = RequestsTagClient(creds)
    return list(client.list_video_tags([video_id]).get(video_id) or []), None


def _print_pack(pack_row: dict[str, Any],
                audit_row: Optional[dict[str, Any]]) -> None:
    print(f"Pack #{pack_row['id']}  status={pack_row['status']}  "
          f"topic={pack_row['topic']}")
    print(f"Title ({pack_row['title_chars']} chars): {pack_row['title']}")
    print(f"Tags ({len(pack_row['tags'])} tags, "
          f"{pack_row['tag_chars']} chars comma-joined, "
          f"{effective_tag_chars(pack_row['tags'])} by YouTube's count):")
    for tag in pack_row["tags"]:
        print(f"  - {tag}")
    print(f"Description ({pack_row['description_bytes']} bytes):")
    print(pack_row["description"])
    if audit_row is not None:
        print(f"\nAudit: {audit_row['verdict'].upper()}")
        for finding in audit_row["findings"]:
            print(f"  [{finding['code']}] {finding['message']}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="generator",
        description="Step 5 — SEO Generator + Quality Auditor "
                    "(DESIGN-CHATGPT-v2.md §1.6/§1.7)")
    parser.add_argument("--channel", default="example_channel",
                        help="channel key (config file name in config/channels/)")
    parser.add_argument("--db", default=None,
                        help="override SQLite database path")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", metavar="VIDEO_ID",
                      help="generate + audit the pack for one SCORING job")
    mode.add_argument("--show", metavar="VIDEO_ID",
                      help="show the stored pack + latest audit for a video")
    args = parser.parse_args(argv)

    cm = ChannelManager()
    try:
        cfg = cm.load(args.channel)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    db_path = args.db or cfg["_paths"]["database_file"]
    registry = VideoRegistry(db_path)
    research = ResearchStore(db_path)
    scoring = ScoringStore(db_path)
    competitors = CompetitorStore(db_path)
    store = GeneratorStore(db_path)
    try:
        if args.show:
            pack_row = store.get_pack(cfg["channel_key"], args.show)
            if pack_row is None:
                print(f"No pack stored for {args.show} — run --run first.")
                return 0
            job = registry.get_job(cfg["channel_key"], args.show)
            print(f"Video: {args.show}  job state: "
                  f"{job['state'] if job else '(no job)'}")
            _print_pack(pack_row,
                        store.latest_audit(cfg["channel_key"], args.show))
            return 0

        existing_tags, note = _fetch_existing_tags(cfg, args.run)
        if note:
            print(f"note: {note}", file=sys.stderr)
        pipeline = Step5Pipeline(cfg, registry, research, scoring,
                                 competitors, store)
        summary = pipeline.run(args.run, existing_tags=existing_tags)
        print(f"Video: {summary['video_id']}  topic: {summary['topic']}  "
              f"job state: {summary['job_state']}")
        print(f"Pack status: {summary['pack_status']}")
        _print_pack(store.get_pack(cfg["channel_key"], args.run),
                    store.latest_audit(cfg["channel_key"], args.run))
        return 0 if summary["audit"]["verdict"] == "pass" else 1
    except (Step5Error, StateTransitionError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
        competitors.close()
        scoring.close()
        research.close()
        registry.close()


if __name__ == "__main__":
    raise SystemExit(main())
