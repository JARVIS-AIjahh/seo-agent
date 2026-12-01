"""VIRAL-SCORE Engine — deterministic keyword scoring (BUILD STEP 4).

Implements DESIGN-CHATGPT-v2.md §1.5 / §2 (model ``VIRAL-SCORE-v1``):

    VS = 0.35*Demand + 0.25*CompetitionWeakness + 0.25*Relevance
       + 0.10*CompetitorEvidence + 0.05*ChannelFit

Every component is 0-100, computed in plain Python from **stored
evidence only** — Step 2's candidate pool (``keyword_candidates`` +
``candidate_evidence``), Step 3's linked competitors
(``job_competitor_evidence`` / ``competitor_topic_videos``), the
channel config, and a persisted channel-wide tag census
(``channel_tag_stats``: on how many of the channel's own videos each
tag is actually used, read once with the owner's read-only token).
No LLM, no randomness, no invented data: when a signal is absent the
component reflects that, and a per-keyword **confidence** records how
much evidence backs the score. Full definitions: README-STEP4.md.

Component summary (exact formulas in README-STEP4.md):
  * Demand — autocomplete strength in the pool (suggestion-tree depth
    of the keyword + exact-suggestion presence/prominence, scaled by
    how many distinct seed queries returned it, + related searches),
    blended with channel-wide proven demand (the tag census: a
    keyword the channel itself tags on most of its videos is a
    broadly demanded term for this content).
  * CompetitionWeakness — inverse incumbent strength among the job's
    linked competitors that target the exact keyword (title phrase
    match / exact tag), weighted by their views/day velocity against
    the field maximum. No incumbents -> weak competition, BUT when a
    keyword has no *direct* demand evidence of its own (no suggestion
    rows, no own-topic tag use, no channel-wide use), "no incumbents"
    is treated as *unknown* competition (heavily gated), not an open
    field.
  * Relevance — keyword vs the job's detected topic: exact topic 100,
    topic phrase contained 80, topic head token 70, otherwise graded
    channel niche/audience/format token overlap
    (25 + 35 * matched-token share), or 5 when nothing matches.
  * CompetitorEvidence — proven competitor use: share of linked
    competitors using the keyword in title (60%) or exact tag (40%).
  * ChannelFit — per-channel: the channel's own same-topic tag
    frequency (its history) blended with config niche/audience token
    fit. The same keyword scores differently on another channel.

Pipeline wiring: scoring a job moves it RESEARCHING -> SCORING (the
legal transition the state machine reserves for this step) and scores
its whole candidate pool. A calibration path (``--score-keyword``)
scores an arbitrary keyword against a topic's stored evidence base —
used for keywords absent from the pool (e.g. 'percentage formula'),
without fabricating pool membership.

This module NEVER writes to YouTube and never touches visibility.

CLI:
  python -m agents.scoring --run VIDEO_ID [--channel KEY] [--refresh-stats]
  python -m agents.scoring --show VIDEO_ID [--channel KEY] [--top N]
  python -m agents.scoring --score-keyword KW --topic T [--video VID]
  python -m agents.scoring --refresh-stats [--channel KEY]
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Protocol

try:  # package import (python -m agents.scoring)
    from .channel_manager import ChannelManager, ConfigError
    from .competitors import CompetitorStore
    from .research import (
        SOURCE_AUTOCOMPLETE,
        SOURCE_CHANNEL_TAGS,
        SOURCE_RELATED,
        ResearchStore,
        RequestsTagClient,
    )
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
    from research import (  # type: ignore
        SOURCE_AUTOCOMPLETE,
        SOURCE_CHANNEL_TAGS,
        SOURCE_RELATED,
        ResearchStore,
        RequestsTagClient,
    )
    from upload_watcher import (  # type: ignore
        AuthRequiredError,
        AuthSetupError,
        StateTransitionError,
        VideoRegistry,
        build_credentials,
    )


class Step4Error(RuntimeError):
    """A Step 4 run cannot proceed (job in wrong state, no topic...)."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


# ---------------------------------------------------------------------------
# Score bands (DESIGN §2)
# ---------------------------------------------------------------------------

def band_for(viral_score: float) -> str:
    if viral_score >= 85:
        return "exceptional"
    if viral_score >= 70:
        return "high"
    if viral_score >= 55:
        return "good"
    if viral_score >= 40:
        return "moderate"
    if viral_score >= 25:
        return "weak"
    return "very weak"


# ---------------------------------------------------------------------------
# Signals + context — the raw, stored evidence a score is computed from
# ---------------------------------------------------------------------------

@dataclass
class KeywordSignals:
    """All stored evidence for ONE keyword against ONE topic base."""

    keyword: str
    keyword_norm: str
    # Step 2 pool evidence (absent/empty when the keyword is not pooled)
    ac_rows: int = 0                       # autocomplete evidence rows
    ac_seeds: int = 0                      # distinct seeds returning it
    ac_best_rank: Optional[int] = None     # best (lowest) suggestion rank
    related_rows: int = 0                  # related-search evidence rows
    prefix_count: int = 0                  # pool suggestions rooted at it
    channel_tags_freq: Optional[int] = None  # own same-topic videos using it
    # Channel-wide tag census (Step 4 snapshot); None = no snapshot
    cw_tagged: Optional[int] = None        # own videos (all topics) using it
    cw_total: Optional[int] = None         # own videos in the census
    # Step 3 competitor evidence (the job's linked top-N for the topic)
    title_velocities: list[float] = field(default_factory=list)
    tag_only_velocities: list[float] = field(default_factory=list)
    tag_match_count: int = 0               # incl. title-matching videos

    @property
    def title_match_count(self) -> int:
        return len(self.title_velocities)


@dataclass
class ScoreContext:
    """Pool/topic-level denominators the components normalise against."""

    topic: str
    cfg: dict[str, Any]
    pool_prefix_max: int = 0        # max prefix_count over the pool
    pool_max_freq: int = 0          # max channel_tags frequency in pool
    competitor_count: int = 0       # linked competitors for the topic
    tag_available_count: int = 0    # of those, how many returned tags
    field_max_velocity: float = 0.0  # max views/day among competitors


@dataclass
class KeywordScore:
    keyword: str
    keyword_norm: str
    demand: float
    competition_weakness: float
    relevance: float
    competitor_evidence: float
    channel_fit: float
    viral_score: float
    band: str
    confidence: float
    evidence_summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "keyword": self.keyword,
            "keyword_norm": self.keyword_norm,
            "demand": self.demand,
            "competition_weakness": self.competition_weakness,
            "relevance": self.relevance,
            "competitor_evidence": self.competitor_evidence,
            "channel_fit": self.channel_fit,
            "viral_score": self.viral_score,
            "band": self.band,
            "confidence": self.confidence,
            "evidence_summary": self.evidence_summary,
        }


# ---------------------------------------------------------------------------
# Component computations — pure, deterministic (see README-STEP4.md)
# ---------------------------------------------------------------------------

def _config_tokens(cfg: dict[str, Any]) -> set[str]:
    """Niche + audience tokens from config, plus the 'class' format
    token every video on a class channel carries in its title."""
    tokens: set[str] = {"class"}
    for text in [cfg.get("niche") or ""] + list(cfg.get("audience") or []):
        for tok in re.split(r"[^a-z0-9]+", _norm(text)):
            if len(tok) >= 3:
                tokens.add(tok)
    return tokens


def _token_match(token: str, targets: set[str]) -> bool:
    """Exact match, or a shared prefix of >= 4 chars (maths ~ mathematics)."""
    if token in targets:
        return True
    for target in targets:
        common = 0
        for a, b in zip(token, target):
            if a != b:
                break
            common += 1
        if common >= 4:
            return True
    return False


def _prefix_count(raws: list[str], keyword_norm: str) -> int:
    """Stored suggestions *rooted at* the keyword: the raw suggestion
    is the keyword itself or continues it at a word boundary (so the
    fragment 'percent' does not claim the 'percentage ...' family)."""
    return sum(1 for raw in raws
               if raw == keyword_norm or raw.startswith(keyword_norm + " "))


def _demand(sig: KeywordSignals, ctx: ScoreContext) -> tuple[float, dict]:
    # Autocomplete strength: suggestion-tree depth (how many stored
    # suggestions are rooted at this keyword, vs the pool maximum),
    # exact-suggestion presence/prominence (scaled by seed breadth —
    # a keyword returned by many different seed queries is stronger
    # evidence than one self-echo from its own seed), related presence.
    prefix_score = (100.0 * sig.prefix_count / ctx.pool_prefix_max
                    if ctx.pool_prefix_max > 0 else 0.0)
    presence = 0.0
    if sig.ac_rows > 0:
        rank = sig.ac_best_rank if sig.ac_best_rank is not None else 7
        seeds = sig.ac_seeds if sig.ac_seeds > 0 else 1
        presence = (30.0 * max(0.0, 1.0 - rank / 15.0)
                    * min(1.0, seeds / 3.0))
    related_bonus = 10.0 if sig.related_rows > 0 else 0.0
    ac = min(100.0, 0.7 * prefix_score + presence + related_bonus)
    # Channel-wide proven demand: the channel's own tag census.
    cw = (100.0 * sig.cw_tagged / sig.cw_total
          if sig.cw_tagged is not None and sig.cw_total else 0.0)
    demand = 0.55 * ac + 0.45 * cw
    return demand, {"ac": round(ac, 2), "prefix_score": round(prefix_score, 2),
                    "presence": round(presence, 2),
                    "related_bonus": related_bonus,
                    "channel_wide": round(cw, 2)}


def _competition_weakness(sig: KeywordSignals,
                          ctx: ScoreContext) -> tuple[float, dict]:
    # Incumbent strength: title-targeting competitors weigh most
    # (0.5 + velocity share); tag-only users weigh less. Velocity is
    # measured against the topic field's maximum views/day.
    def ratio(vel: Optional[float]) -> float:
        if vel is None or ctx.field_max_velocity <= 0:
            return 0.0
        return vel / ctx.field_max_velocity

    strength = sum(0.5 + ratio(v) for v in sig.title_velocities)
    strength += sum(0.15 + 0.3 * ratio(v) for v in sig.tag_only_velocities)
    raw = 100.0 * math.exp(-strength)
    # Honesty gate: a keyword with no DIRECT demand evidence of its
    # own (never suggested, never tagged by the channel on this topic
    # or channel-wide) has *unknown* competition — "no incumbents
    # observed" must not be read as an open field. (Derived signals
    # like prefix depth do not lift the gate: they describe other
    # keywords' suggestions, not demand for this phrase itself.)
    gated = (sig.ac_rows == 0 and sig.related_rows == 0
             and sig.channel_tags_freq is None and not sig.cw_tagged)
    weakness = 0.15 * raw if gated else raw
    return weakness, {"incumbent_strength": round(strength, 4),
                      "raw": round(raw, 2), "gate_applied": gated}


def _relevance(sig: KeywordSignals, ctx: ScoreContext) -> float:
    topic = _norm(ctx.topic)
    kw = sig.keyword_norm
    if not topic or not kw:
        return 5.0
    if kw == topic:
        return 100.0
    if re.search(r"(?<![a-z0-9])" + re.escape(topic) + r"(?![a-z0-9])", kw):
        return 80.0
    head = topic.split(" ")[0]
    if head in kw.split(" "):
        return 70.0
    # Graded channel-vocabulary overlap: how much of the keyword is
    # built from the channel's niche/audience/format tokens (a maths
    # class on a maths-class channel is on-topic even when it is not
    # this chapter; a lone borrowed token is weaker).
    targets = _config_tokens(ctx.cfg)
    tokens = kw.split(" ")
    matched = sum(1 for tok in tokens if _token_match(tok, targets))
    if matched:
        return 25.0 + 35.0 * matched / len(tokens)
    return 5.0


def _competitor_evidence(sig: KeywordSignals,
                         ctx: ScoreContext) -> float:
    title_share = (sig.title_match_count / ctx.competitor_count
                   if ctx.competitor_count else 0.0)
    tag_share = (sig.tag_match_count / ctx.tag_available_count
                 if ctx.tag_available_count else 0.0)
    return 100.0 * (0.6 * title_share + 0.4 * tag_share)


def _channel_fit(sig: KeywordSignals, ctx: ScoreContext) -> float:
    freq_part = (100.0 * sig.channel_tags_freq / ctx.pool_max_freq
                 if sig.channel_tags_freq is not None
                 and ctx.pool_max_freq > 0 else 0.0)
    tokens = sig.keyword_norm.split(" ")
    targets = _config_tokens(ctx.cfg)
    matched = sum(1 for tok in tokens if _token_match(tok, targets))
    config_fit = 100.0 * matched / len(tokens) if tokens else 0.0
    return 0.7 * freq_part + 0.3 * config_fit


def _confidence(sig: KeywordSignals) -> float:
    n = (sig.ac_rows + sig.related_rows
         + min(sig.channel_tags_freq or 0, 10)
         + sig.title_match_count + sig.tag_match_count
         + (min(sig.cw_tagged, 10) if sig.cw_tagged is not None else 0))
    return round(100.0 * (1.0 - math.exp(-n / 8.0)), 1)


def score_keyword(sig: KeywordSignals, ctx: ScoreContext) -> KeywordScore:
    """The VIRAL-SCORE for one keyword. Pure + deterministic."""
    demand, demand_detail = _demand(sig, ctx)
    weakness, weakness_detail = _competition_weakness(sig, ctx)
    relevance = _relevance(sig, ctx)
    comp_evidence = _competitor_evidence(sig, ctx)
    fit = _channel_fit(sig, ctx)
    vs = (0.35 * demand + 0.25 * weakness + 0.25 * relevance
          + 0.10 * comp_evidence + 0.05 * fit)
    summary = {
        "topic": ctx.topic,
        "ac_rows": sig.ac_rows, "ac_seeds": sig.ac_seeds,
        "ac_best_rank": sig.ac_best_rank,
        "related_rows": sig.related_rows,
        "prefix_count": sig.prefix_count,
        "pool_prefix_max": ctx.pool_prefix_max,
        "channel_tags_freq": sig.channel_tags_freq,
        "pool_max_freq": ctx.pool_max_freq,
        "cw_tagged": sig.cw_tagged, "cw_total": sig.cw_total,
        "title_matches": sig.title_match_count,
        "tag_matches": sig.tag_match_count,
        "competitor_count": ctx.competitor_count,
        "tag_available_count": ctx.tag_available_count,
        "field_max_velocity": ctx.field_max_velocity,
        "demand_detail": demand_detail,
        "competition_detail": weakness_detail,
    }
    return KeywordScore(
        keyword=sig.keyword, keyword_norm=sig.keyword_norm,
        demand=round(demand, 2), competition_weakness=round(weakness, 2),
        relevance=round(relevance, 2),
        competitor_evidence=round(comp_evidence, 2),
        channel_fit=round(fit, 2), viral_score=round(vs, 2),
        band=band_for(vs), confidence=_confidence(sig),
        evidence_summary=summary)


# ---------------------------------------------------------------------------
# Signal extraction from stored evidence
# ---------------------------------------------------------------------------

def signals_from_candidate(candidate: dict[str, Any],
                           pool_raws: list[str]) -> KeywordSignals:
    """Step 2 evidence rows -> signals (competitor/CW filled in later)."""
    sig = KeywordSignals(keyword=candidate["keyword"],
                         keyword_norm=candidate["keyword_norm"])
    ranks: list[int] = []
    seeds: set[str] = set()
    for ev in candidate.get("evidence", []):
        if ev["source"] == SOURCE_AUTOCOMPLETE:
            sig.ac_rows += 1
            if ev.get("seed"):
                seeds.add(ev["seed"])
            rank = (ev.get("detail") or {}).get("rank")
            if isinstance(rank, int):
                ranks.append(rank)
        elif ev["source"] == SOURCE_RELATED:
            sig.related_rows += 1
        elif ev["source"] == SOURCE_CHANNEL_TAGS:
            freq = (ev.get("detail") or {}).get("frequency")
            if isinstance(freq, int):
                sig.channel_tags_freq = max(sig.channel_tags_freq or 0, freq)
    sig.ac_seeds = len(seeds)
    sig.ac_best_rank = min(ranks) if ranks else None
    sig.prefix_count = _prefix_count(pool_raws, sig.keyword_norm)
    return sig


def add_competitor_signals(sig: KeywordSignals,
                           competitors: list[dict[str, Any]]) -> None:
    """Match the keyword against linked competitors (title phrase /
    exact tag), recording velocities for the weakness component."""
    for comp in sorted(competitors, key=lambda c: c["video_id"]):
        vel = comp.get("views_per_day")
        in_title = sig.keyword_norm in _norm(comp.get("title"))
        tags = comp.get("tags") or []
        in_tags = sig.keyword_norm in {_norm(t) for t in tags}
        if in_tags:
            sig.tag_match_count += 1
        if in_title:
            sig.title_velocities.append(vel if vel is not None else 0.0)
        elif in_tags:
            sig.tag_only_velocities.append(vel if vel is not None else 0.0)


def build_context(topic: str, cfg: dict[str, Any],
                  candidates: list[dict[str, Any]],
                  competitors: list[dict[str, Any]]) -> ScoreContext:
    raws: list[str] = []
    max_freq = 0
    for cand in candidates:
        for ev in cand.get("evidence", []):
            if ev["source"] in (SOURCE_AUTOCOMPLETE, SOURCE_RELATED):
                raws.append(_norm(ev["raw"]))
            elif ev["source"] == SOURCE_CHANNEL_TAGS:
                freq = (ev.get("detail") or {}).get("frequency")
                if isinstance(freq, int):
                    max_freq = max(max_freq, freq)
    prefix_max = 0
    for cand in candidates:
        prefix_max = max(prefix_max,
                         _prefix_count(raws, cand["keyword_norm"]))
    velocities = [c["views_per_day"] for c in competitors
                  if c.get("views_per_day") is not None]
    return ScoreContext(
        topic=topic, cfg=cfg, pool_prefix_max=prefix_max,
        pool_max_freq=max_freq, competitor_count=len(competitors),
        tag_available_count=sum(1 for c in competitors
                                if c.get("tags_available")),
        field_max_velocity=max(velocities) if velocities else 0.0)


def pool_raw_norms(candidates: list[dict[str, Any]]) -> list[str]:
    return [_norm(ev["raw"]) for cand in candidates
            for ev in cand.get("evidence", [])
            if ev["source"] in (SOURCE_AUTOCOMPLETE, SOURCE_RELATED)]


# ---------------------------------------------------------------------------
# Persistence — Step 4 tables in the same SQLite DB (Steps 1-3 intact)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS keyword_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    channel_key TEXT NOT NULL,
    video_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    keyword TEXT NOT NULL,
    keyword_norm TEXT NOT NULL,
    demand REAL NOT NULL,
    competition_weakness REAL NOT NULL,
    relevance REAL NOT NULL,
    competitor_evidence REAL NOT NULL,
    channel_fit REAL NOT NULL,
    viral_score REAL NOT NULL,
    band TEXT NOT NULL,
    confidence REAL NOT NULL,
    evidence_summary TEXT NOT NULL,
    scored_at TEXT NOT NULL,
    UNIQUE (job_id, keyword_norm)
);
CREATE TABLE IF NOT EXISTS calibration_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_key TEXT NOT NULL,
    topic TEXT NOT NULL,
    base_job_id INTEGER,
    base_video_id TEXT,
    keyword TEXT NOT NULL,
    keyword_norm TEXT NOT NULL,
    in_pool INTEGER NOT NULL DEFAULT 0,
    demand REAL NOT NULL,
    competition_weakness REAL NOT NULL,
    relevance REAL NOT NULL,
    competitor_evidence REAL NOT NULL,
    channel_fit REAL NOT NULL,
    viral_score REAL NOT NULL,
    band TEXT NOT NULL,
    confidence REAL NOT NULL,
    evidence_summary TEXT NOT NULL,
    scored_at TEXT NOT NULL,
    UNIQUE (channel_key, topic, keyword_norm)
);
CREATE TABLE IF NOT EXISTS channel_tag_stats (
    channel_key TEXT NOT NULL,
    keyword_norm TEXT NOT NULL,
    tagged_videos INTEGER NOT NULL,
    computed_at TEXT NOT NULL,
    PRIMARY KEY (channel_key, keyword_norm)
);
CREATE TABLE IF NOT EXISTS channel_tag_stats_meta (
    channel_key TEXT PRIMARY KEY,
    total_videos INTEGER NOT NULL,
    computed_at TEXT NOT NULL
);
"""

_SCORE_COLS = ("demand, competition_weakness, relevance,"
               " competitor_evidence, channel_fit, viral_score, band,"
               " confidence, evidence_summary, scored_at")


class ScoringStore:
    """SQLite persistence for scores + the channel tag census."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- channel tag census --------------------------------------------------
    def stats_meta(self, channel_key: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM channel_tag_stats_meta WHERE channel_key = ?",
            (channel_key,)).fetchone()
        return dict(row) if row else None

    def save_stats(self, channel_key: str, counts: dict[str, int],
                   total_videos: int) -> None:
        now = _utcnow()
        self.conn.execute(
            "DELETE FROM channel_tag_stats WHERE channel_key = ?",
            (channel_key,))
        for keyword_norm in sorted(counts):
            self.conn.execute(
                "INSERT INTO channel_tag_stats (channel_key, keyword_norm,"
                " tagged_videos, computed_at) VALUES (?, ?, ?, ?)",
                (channel_key, keyword_norm, counts[keyword_norm], now))
        self.conn.execute(
            "INSERT INTO channel_tag_stats_meta (channel_key,"
            " total_videos, computed_at) VALUES (?, ?, ?)"
            " ON CONFLICT(channel_key) DO UPDATE SET"
            " total_videos=excluded.total_videos,"
            " computed_at=excluded.computed_at",
            (channel_key, total_videos, now))
        self.conn.commit()

    def get_stats(self, channel_key: str,
                  keyword_norm: str) -> tuple[Optional[int], Optional[int]]:
        """(tagged_videos, total_videos); (None, None) = no snapshot."""
        meta = self.stats_meta(channel_key)
        if meta is None:
            return None, None
        row = self.conn.execute(
            "SELECT tagged_videos FROM channel_tag_stats"
            " WHERE channel_key = ? AND keyword_norm = ?",
            (channel_key, keyword_norm)).fetchone()
        return (row["tagged_videos"] if row else 0), meta["total_videos"]

    # -- job scores ------------------------------------------------------------
    def replace_scores(self, job: dict[str, Any], topic: str,
                       scores: list[KeywordScore]) -> int:
        self.conn.execute("DELETE FROM keyword_scores WHERE job_id = ?",
                          (job["job_id"],))
        now = _utcnow()
        for score in scores:
            self.conn.execute(
                f"INSERT INTO keyword_scores (job_id, channel_key,"
                f" video_id, topic, keyword, keyword_norm, {_SCORE_COLS})"
                f" VALUES ({', '.join('?' * 16)})",
                (job["job_id"], job["channel_key"], job["video_id"], topic,
                 score.keyword, score.keyword_norm, score.demand,
                 score.competition_weakness, score.relevance,
                 score.competitor_evidence, score.channel_fit,
                 score.viral_score, score.band, score.confidence,
                 json.dumps(score.evidence_summary, ensure_ascii=False),
                 now))
        self.conn.commit()
        return len(scores)

    def list_scores(self, channel_key: str,
                    video_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM keyword_scores WHERE channel_key = ?"
            " AND video_id = ? ORDER BY viral_score DESC, keyword_norm",
            (channel_key, video_id)).fetchall()
        out = []
        for row in rows:
            rec = dict(row)
            rec["evidence_summary"] = json.loads(rec["evidence_summary"])
            out.append(rec)
        return out

    # -- calibration scores ------------------------------------------------------
    def save_calibration(self, channel_key: str, topic: str,
                         base_job: Optional[dict[str, Any]],
                         score: KeywordScore, in_pool: bool) -> None:
        self.conn.execute(
            f"INSERT INTO calibration_scores (channel_key, topic,"
            f" base_job_id, base_video_id, keyword, keyword_norm, in_pool,"
            f" {_SCORE_COLS}) VALUES ({', '.join('?' * 17)})"
            " ON CONFLICT(channel_key, topic, keyword_norm) DO UPDATE SET"
            " base_job_id=excluded.base_job_id,"
            " base_video_id=excluded.base_video_id,"
            " in_pool=excluded.in_pool, demand=excluded.demand,"
            " competition_weakness=excluded.competition_weakness,"
            " relevance=excluded.relevance,"
            " competitor_evidence=excluded.competitor_evidence,"
            " channel_fit=excluded.channel_fit,"
            " viral_score=excluded.viral_score, band=excluded.band,"
            " confidence=excluded.confidence,"
            " evidence_summary=excluded.evidence_summary,"
            " scored_at=excluded.scored_at",
            (channel_key, topic,
             base_job["job_id"] if base_job else None,
             base_job["video_id"] if base_job else None,
             score.keyword, score.keyword_norm, 1 if in_pool else 0,
             score.demand, score.competition_weakness, score.relevance,
             score.competitor_evidence, score.channel_fit,
             score.viral_score, score.band, score.confidence,
             json.dumps(score.evidence_summary, ensure_ascii=False),
             _utcnow()))
        self.conn.commit()

    def list_calibration(self, channel_key: str,
                         topic: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM calibration_scores WHERE channel_key = ?"
            " AND topic = ? ORDER BY viral_score DESC, keyword_norm",
            (channel_key, topic)).fetchall()
        out = []
        for row in rows:
            rec = dict(row)
            rec["evidence_summary"] = json.loads(rec["evidence_summary"])
            rec["in_pool"] = bool(rec["in_pool"])
            out.append(rec)
        return out


# ---------------------------------------------------------------------------
# Channel tag census — the channel's OWN tags across ALL its videos
# ---------------------------------------------------------------------------

class TagStatsProvider(Protocol):
    def tag_counts(self, video_ids: list[str]) -> dict[str, int]:
        """keyword_norm -> number of those videos carrying the tag."""
        ...


class RequestsTagStatsProvider:
    """Census over the channel's own videos (owner token; tags of own
    videos are owner-visible — DESIGN §8). Read-only."""

    def __init__(self, credentials: Any) -> None:
        self._client = RequestsTagClient(credentials)

    def tag_counts(self, video_ids: list[str]) -> dict[str, int]:
        tags_by_video = self._client.list_video_tags(video_ids)
        counts: dict[str, int] = {}
        for tags in tags_by_video.values():
            for norm in {_norm(t) for t in tags}:
                if norm:
                    counts[norm] = counts.get(norm, 0) + 1
        return counts


# ---------------------------------------------------------------------------
# Engine — pipeline scoring + calibration path
# ---------------------------------------------------------------------------

class ScoringEngine:
    def __init__(self, cfg: dict[str, Any], registry: VideoRegistry,
                 research: ResearchStore, competitors: CompetitorStore,
                 store: ScoringStore) -> None:
        self.cfg = cfg
        self.channel_key = cfg["channel_key"]
        self.registry = registry
        self.research = research
        self.competitors = competitors
        self.store = store

    # -- census ------------------------------------------------------------------
    def refresh_stats(self, provider: TagStatsProvider) -> dict[str, Any]:
        videos = self.registry.list_videos(self.channel_key)
        counts = provider.tag_counts([v["video_id"] for v in videos])
        self.store.save_stats(self.channel_key, counts, len(videos))
        return {"total_videos": len(videos),
                "distinct_tags": len(counts)}

    def _apply_stats(self, sig: KeywordSignals) -> None:
        tagged, total = self.store.get_stats(self.channel_key,
                                             sig.keyword_norm)
        sig.cw_tagged, sig.cw_total = tagged, total

    # -- shared evidence loading ---------------------------------------------------
    def _competitors_for_job(self, video_id: str,
                             topic: str) -> list[dict[str, Any]]:
        """The job's linked competitors, velocities merged in from the
        topic ranking (job_competitor_evidence carries no velocity)."""
        linked = self.competitors.list_job_evidence(self.channel_key,
                                                    video_id)
        velocities = {rec["video_id"]: rec.get("views_per_day")
                      for rec in self.competitors.list_topic_videos(
                          self.channel_key, topic)}
        for rec in linked:
            rec["views_per_day"] = velocities.get(rec["video_id"])
        return linked

    def _score_candidates(self, topic: str,
                          candidates: list[dict[str, Any]],
                          competitors: list[dict[str, Any]]
                          ) -> list[KeywordScore]:
        ctx = build_context(topic, self.cfg, candidates, competitors)
        raws = pool_raw_norms(candidates)
        scores = []
        for cand in sorted(candidates, key=lambda c: c["keyword_norm"]):
            sig = signals_from_candidate(cand, raws)
            add_competitor_signals(sig, competitors)
            self._apply_stats(sig)
            scores.append(score_keyword(sig, ctx))
        scores.sort(key=lambda s: (-s.viral_score, s.keyword_norm))
        return scores

    # -- pipeline: RESEARCHING -> SCORING -------------------------------------------
    def score_job(self, video_id: str) -> dict[str, Any]:
        job = self.registry.get_job(self.channel_key, video_id)
        if job is None:
            raise Step4Error(
                f"no job for video {video_id} on channel "
                f"{self.channel_key} — run Steps 1-2 first")
        if job["state"] not in ("RESEARCHING", "SCORING"):
            raise Step4Error(
                f"job for {video_id} is in state {job['state']} — "
                "VIRAL-SCORE runs on a RESEARCHING job (run Steps 2-3 "
                "first; later states belong to later steps)")
        topic_row = self.research.get_topic(self.channel_key, video_id)
        if topic_row is None or not topic_row.get("topic"):
            raise Step4Error(
                f"no detected topic stored for video {video_id} — "
                "run Step 2 (agents.research --run) first")
        topic = topic_row["topic"]
        candidates = self.research.list_candidates(self.channel_key,
                                                   video_id)
        if not candidates:
            raise Step4Error(
                f"no candidate pool stored for video {video_id} — "
                "run Step 2 first")
        competitors = self._competitors_for_job(video_id, topic)
        if job["state"] == "RESEARCHING":
            job = self.registry.transition_job(
                self.channel_key, video_id, "SCORING",
                note="step4: viral scoring")
        scores = self._score_candidates(topic, candidates, competitors)
        self.store.replace_scores(job, topic, scores)
        return {
            "video_id": video_id, "job_state": job["state"],
            "topic": topic, "scored": len(scores),
            "competitors_used": len(competitors),
            "stats_snapshot": self.store.stats_meta(self.channel_key),
            "top": [s.to_dict() for s in scores[:15]],
            "scores": scores,
        }

    # -- calibration path -------------------------------------------------------------
    def find_topic_base(self, topic: str,
                        video_id: Optional[str] = None) -> dict[str, Any]:
        """The evidence base for a topic: one job's stored pool +
        linked competitors. Deterministic: the given video's job, else
        the earliest job with this stored topic and a candidate pool."""
        if video_id is not None:
            job = self.registry.get_job(self.channel_key, video_id)
            if job is None:
                raise Step4Error(f"no job for video {video_id}")
            row = self.research.get_topic(self.channel_key, video_id)
            if row is None or row.get("topic") != topic:
                raise Step4Error(
                    f"job for {video_id} has topic "
                    f"{(row or {}).get('topic')!r}, not {topic!r}")
            return job
        rows = self.store.conn.execute(
            "SELECT j.* FROM jobs j JOIN job_topics t"
            " ON t.job_id = j.job_id WHERE j.channel_key = ?"
            " AND t.topic = ? ORDER BY j.job_id",
            (self.channel_key, topic)).fetchall()
        for row in rows:
            job = dict(row)
            if self.research.list_candidates(self.channel_key,
                                             job["video_id"]):
                return job
        raise Step4Error(
            f"no job with a stored candidate pool for topic {topic!r} "
            f"on channel {self.channel_key} — run Steps 2-3 first")

    def score_arbitrary(self, topic: str, keyword: str,
                        video_id: Optional[str] = None) -> dict[str, Any]:
        """Score ANY keyword against a topic's stored evidence base.

        Pool membership is never fabricated: a keyword outside the
        pool simply has no pool evidence (its Demand/Relevance/
        competitor/CW signals still compute from the base)."""
        base_job = self.find_topic_base(topic, video_id)
        base_video = base_job["video_id"]
        candidates = self.research.list_candidates(self.channel_key,
                                                   base_video)
        competitors = self._competitors_for_job(base_video, topic)
        ctx = build_context(topic, self.cfg, candidates, competitors)
        raws = pool_raw_norms(candidates)
        keyword_norm = _norm(keyword)
        pooled = next((c for c in candidates
                       if c["keyword_norm"] == keyword_norm), None)
        if pooled is not None:
            sig = signals_from_candidate(pooled, raws)
        else:
            sig = KeywordSignals(keyword=keyword.strip(),
                                 keyword_norm=keyword_norm)
            sig.prefix_count = _prefix_count(raws, keyword_norm)
        add_competitor_signals(sig, competitors)
        self._apply_stats(sig)
        score = score_keyword(sig, ctx)
        self.store.save_calibration(self.channel_key, topic, base_job,
                                    score, in_pool=pooled is not None)
        return {"topic": topic, "base_video_id": base_video,
                "in_pool": pooled is not None, "score": score.to_dict()}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_ranked(scores: list[dict[str, Any]], top: int) -> None:
    for i, rec in enumerate(scores[:top], start=1):
        print(f"  #{i:>2} {rec['viral_score']:>6.2f} [{rec['band']:<11}] "
              f"conf={rec['confidence']:>5.1f}  {rec['keyword']}")
        print(f"       D={rec['demand']:.1f} W={rec['competition_weakness']:.1f} "
              f"R={rec['relevance']:.1f} E={rec['competitor_evidence']:.1f} "
              f"F={rec['channel_fit']:.1f}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="scoring",
        description="Step 4 — VIRAL-SCORE Engine (DESIGN-CHATGPT-v2.md §2)")
    parser.add_argument("--channel", default="gagan_fan_club",
                        help="channel key (config file name in config/channels/)")
    parser.add_argument("--db", default=None,
                        help="override SQLite database path")
    parser.add_argument("--top", type=int, default=15,
                        help="rows to print for --run / --show")
    parser.add_argument("--refresh-stats", action="store_true",
                        help="(re)build the channel tag census via the API")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", metavar="VIDEO_ID",
                      help="score one RESEARCHING job's pool (-> SCORING)")
    mode.add_argument("--show", metavar="VIDEO_ID",
                      help="show stored ranked scores for one video")
    mode.add_argument("--score-keyword", metavar="KEYWORD",
                      help="calibration path: score any keyword against "
                           "a topic's evidence base (needs --topic)")
    mode.add_argument("--stats", action="store_true",
                      help="build/refresh the census and report it")
    parser.add_argument("--topic", default=None, metavar="TOPIC",
                        help="topic for --score-keyword")
    parser.add_argument("--video", default=None, metavar="VIDEO_ID",
                        help="evidence-base video for --score-keyword")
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
    competitors = CompetitorStore(db_path)
    store = ScoringStore(db_path)
    try:
        engine = ScoringEngine(cfg, registry, research, competitors, store)

        if args.show:
            scores = store.list_scores(cfg["channel_key"], args.show)
            if not scores:
                print(f"No scores stored for {args.show} — "
                      "run --run first.")
                return 0
            print(f"Video: {args.show}  ({len(scores)} keywords scored, "
                  f"topic {scores[0]['topic']})")
            _print_ranked(scores, args.top)
            return 0

        def ensure_stats(force: bool) -> None:
            if not force and store.stats_meta(cfg["channel_key"]):
                return
            try:
                creds = build_credentials(cfg)
            except (AuthRequiredError, AuthSetupError) as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                raise SystemExit(2)
            summary = engine.refresh_stats(RequestsTagStatsProvider(creds))
            print(f"Tag census: {summary['distinct_tags']} distinct tags "
                  f"across {summary['total_videos']} videos")

        if args.stats:
            ensure_stats(force=True)
            return 0

        if args.run:
            if args.refresh_stats:
                ensure_stats(force=True)
            else:
                ensure_stats(force=False)
            summary = engine.score_job(args.run)
            scores = summary.pop("scores")
            summary.pop("top", None)
            print(json.dumps(summary, indent=2, ensure_ascii=False,
                             default=str))
            print(f"\nTop {min(args.top, len(scores))} of {len(scores)}:")
            _print_ranked([s.to_dict() for s in scores], args.top)
            return 0

        # --score-keyword
        if not args.topic:
            print("ERROR: --score-keyword needs --topic", file=sys.stderr)
            return 2
        ensure_stats(force=False)
        result = engine.score_arbitrary(args.topic, args.score_keyword,
                                        video_id=args.video)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (Step4Error, StateTransitionError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
        competitors.close()
        research.close()
        registry.close()


if __name__ == "__main__":
    raise SystemExit(main())
