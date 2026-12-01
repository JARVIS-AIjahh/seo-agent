"""Topic Detector — extracts a video's chapter/topic from its title.

Part of BUILD STEP 2 (see DESIGN-CHATGPT-v2.md §1.4, §6 Step 2).

How detection works (config governs — nothing channel-specific is
hard-coded here; topics come from the channel config's ``topic_keywords``):

  1. Every config topic is searched in the title on word boundaries.
     A match whose span is fully inside another topic's span is dropped
     (the longer, more specific phrase wins).
  2. Exactly one surviving topic  -> ``detected``.
     More than one                 -> ``ambiguous``  (needs review).
     None                          -> ``no_match``   (needs review).
  3. Independently, the channel's title format is parsed
     (``Class - N || <Chapter> By <Teacher> || <Chapter> ... Playlist``)
     to extract the class number, the raw chapter phrase and the teacher
     name. When no config topic matches, the extracted chapter phrase is
     recorded as a *suggestion* in the evidence — it is NEVER silently
     used as the topic (Boss's rule: ambiguous/unmatched titles are
     flagged needs-review, never guessed).

A human can override with an explicit topic; that is recorded as
``override`` so the audit trail shows a person, not the detector,
chose it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

STATUS_DETECTED = "detected"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_NO_MATCH = "no_match"
STATUS_OVERRIDE = "override"

#: Statuses a human must resolve before research may run.
NEEDS_REVIEW_STATUSES = (STATUS_AMBIGUOUS, STATUS_NO_MATCH)


def _normalize(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


@dataclass
class TitleFormat:
    """Pieces parsed out of the channel's ``Class - N || ...`` format."""

    class_number: Optional[int] = None
    chapter_phrase: Optional[str] = None
    teacher: Optional[str] = None
    segments: list[str] = field(default_factory=list)


@dataclass
class TopicResult:
    status: str                                # detected|ambiguous|no_match|override
    topic: Optional[str]                       # set only for detected/override
    matched_topics: list[str]                  # config topics found in the title
    title_format: TitleFormat
    reason: str                                # human-readable explanation
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def needs_review(self) -> bool:
        return self.status in NEEDS_REVIEW_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "topic": self.topic,
            "matched_topics": list(self.matched_topics),
            "class_number": self.title_format.class_number,
            "chapter_phrase": self.title_format.chapter_phrase,
            "teacher": self.title_format.teacher,
            "needs_review": self.needs_review,
            "reason": self.reason,
            "evidence": self.evidence,
        }


_CLASS_RE = re.compile(r"class\s*[-–—]?\s*(\d+)", re.IGNORECASE)
# "<Chapter> By <Teacher>" with an optional trailing "Playlist".
_BY_RE = re.compile(
    r"^(?P<chapter>.+?)\s+by\s+(?P<teacher>.+?)(?:\s+playlist)?$",
    re.IGNORECASE,
)


def parse_title_format(title: Optional[str]) -> TitleFormat:
    """Parse the ``Class - N || <Chapter> By <Teacher> || ...`` format.

    Tolerant of missing segments and irregular whitespace; anything it
    cannot recognise simply stays None (never guessed).
    """
    fmt = TitleFormat()
    text = _normalize(title)
    if not text:
        return fmt
    m = _CLASS_RE.search(text)
    if m:
        fmt.class_number = int(m.group(1))
    fmt.segments = [s for s in (_normalize(p) for p in text.split("||")) if s]
    for segment in fmt.segments:
        if _CLASS_RE.fullmatch(segment):
            continue  # the "Class - N" segment carries no chapter
        m = _BY_RE.match(segment)
        if m:
            fmt.chapter_phrase = _normalize(m.group("chapter"))
            fmt.teacher = _normalize(m.group("teacher"))
            break
    return fmt


def _topic_spans(title_lower: str, topics: list[str]) -> list[tuple[str, int, int]]:
    """(topic, start, end) for each config topic found on word boundaries."""
    spans: list[tuple[str, int, int]] = []
    for topic in topics:
        pattern = r"(?<![a-z0-9])" + re.escape(topic.lower()) + r"(?![a-z0-9])"
        for m in re.finditer(pattern, title_lower):
            spans.append((topic, m.start(), m.end()))
    # Drop any span fully contained in a *different* topic's span — the
    # longer phrase is the more specific (and intended) match.
    kept: list[tuple[str, int, int]] = []
    for topic, start, end in spans:
        contained = any(
            other != topic and o_start <= start and end <= o_end
            for other, o_start, o_end in spans
        )
        if not contained:
            kept.append((topic, start, end))
    return kept


def detect_topic(title: Optional[str], cfg: dict[str, Any],
                 override: Optional[str] = None) -> TopicResult:
    """Detect the topic of one video title against the channel config."""
    fmt = parse_title_format(title)
    topics = list(cfg.get("topic_keywords") or [])

    if override and override.strip():
        topic = override.strip()
        return TopicResult(
            status=STATUS_OVERRIDE,
            topic=topic,
            matched_topics=[],
            title_format=fmt,
            reason=f"topic set by explicit human override: '{topic}'",
            evidence={"override": topic, "in_config": topic in topics},
        )

    title_lower = _normalize(title).lower()
    spans = _topic_spans(title_lower, topics)
    matched: list[str] = []
    for topic, _s, _e in spans:
        if topic not in matched:
            matched.append(topic)
    evidence: dict[str, Any] = {
        "spans": [{"topic": t, "start": s, "end": e} for t, s, e in spans],
        "segments": fmt.segments,
    }
    if fmt.chapter_phrase:
        evidence["chapter_phrase"] = fmt.chapter_phrase

    if len(matched) == 1:
        return TopicResult(
            status=STATUS_DETECTED,
            topic=matched[0],
            matched_topics=matched,
            title_format=fmt,
            reason=f"exactly one config topic in title: '{matched[0]}'",
            evidence=evidence,
        )
    if len(matched) > 1:
        return TopicResult(
            status=STATUS_AMBIGUOUS,
            topic=None,
            matched_topics=matched,
            title_format=fmt,
            reason=("multiple config topics in title ("
                    + ", ".join(matched) + ") — needs review, not guessed"),
            evidence=evidence,
        )
    reason = "no config topic found in title — needs review, not guessed"
    if fmt.chapter_phrase:
        reason += (f"; title format suggests chapter '{fmt.chapter_phrase}' "
                   "which is not in the channel config's topic list")
    return TopicResult(
        status=STATUS_NO_MATCH,
        topic=None,
        matched_topics=[],
        title_format=fmt,
        reason=reason,
        evidence=evidence,
    )
