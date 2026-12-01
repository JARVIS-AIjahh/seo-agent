"""Research Foundation — keyword candidate gathering for one video's topic.

Part of BUILD STEP 2 (see DESIGN-CHATGPT-v2.md §1.4, §6 Step 2).

For a job whose topic has been detected (agents/topic_detector.py), this
module gathers **>= 30 evidence-backed keyword candidates** from free
public signals only — no paid APIs, no vidIQ credits, and NOTHING is
invented: every candidate carries the evidence that produced it
(source + the seed/query + the raw string the source returned).

Sources (DESIGN §1.4):
  * ``youtube_autocomplete`` — the public YouTube suggest endpoint
    (suggestqueries.google.com, ds=yt) for seed queries built from the
    topic + channel config (modifiers, audience, teacher name).
  * ``related_search`` — "searches related to" expansions: the top
    first-level suggestions are themselves queried, and their
    suggestions recorded as related-search evidence. (YouTube's
    results-page related-searches block has no free API; depth-2
    autocomplete expansion is the same signal from the same endpoint.)
  * ``channel_title`` — phrases from the channel's OWN same-topic video
    titles (registry data), with the number of videos using them.
  * ``channel_tags`` — tags on the channel's OWN same-topic videos,
    read with the owner's read-only token (own tags are visible to the
    owner via the Data API; competitor tags are Step 3 and partial by
    design — §8).

State machine wiring (DESIGN §1.3): a job advances
DETECTED -> WAITING -> ANALYZING (topic detection) -> RESEARCHING
(candidate gathering), one legal transition at a time, with results
persisted in SQLite (new tables ``job_topics``, ``keyword_candidates``,
``candidate_evidence`` — Step 1 tables are untouched). A needs-review
topic (ambiguous / no match) moves the job to FAILED with a
``needs_review:`` error so a human resolves it; an explicit topic
override requeues it (FAILED -> DETECTED is a legal transition).

This module NEVER writes to YouTube and never touches visibility.

CLI:
  python -m agents.research --run VIDEO_ID  [--channel KEY] [--topic T]
  python -m agents.research --show VIDEO_ID [--channel KEY]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Protocol

try:  # package import (python -m agents.research)
    from .channel_manager import ChannelManager, ConfigError
    from .topic_detector import TopicResult, detect_topic, parse_title_format
    from .upload_watcher import (
        AuthRequiredError,
        AuthSetupError,
        RequestsYouTubeClient,
        StateTransitionError,
        VideoRegistry,
        build_credentials,
    )
except ImportError:  # direct script execution
    from channel_manager import ChannelManager, ConfigError  # type: ignore
    from topic_detector import TopicResult, detect_topic, parse_title_format  # type: ignore
    from upload_watcher import (  # type: ignore
        AuthRequiredError,
        AuthSetupError,
        RequestsYouTubeClient,
        StateTransitionError,
        VideoRegistry,
        build_credentials,
    )


class Step2Error(RuntimeError):
    """A Step 2 run cannot proceed (unknown video, job too far along...)."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


# ---------------------------------------------------------------------------
# Candidates + evidence
# ---------------------------------------------------------------------------

SOURCE_AUTOCOMPLETE = "youtube_autocomplete"
SOURCE_RELATED = "related_search"
SOURCE_CHANNEL_TITLE = "channel_title"
SOURCE_CHANNEL_TAGS = "channel_tags"

_CLASS_LABEL_RE = re.compile(r"^class\s*[-–—]?\s*\d+$")
MAX_KEYWORD_CHARS = 100  # structural noise filter; tags share a 500 budget


@dataclass
class Evidence:
    source: str                 # one of the SOURCE_* constants
    raw: str                    # exact string the source returned/observed
    seed: Optional[str] = None  # query that produced it, when applicable
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "seed": self.seed,
                "raw": self.raw, "detail": self.detail}


@dataclass
class Candidate:
    keyword: str                       # display form (first-seen raw)
    keyword_norm: str                  # dedupe key
    evidence: list[Evidence] = field(default_factory=list)

    @property
    def sources(self) -> list[str]:
        seen: list[str] = []
        for ev in self.evidence:
            if ev.source not in seen:
                seen.append(ev.source)
        return seen


class CandidatePool:
    """Merges raw observations into deduped, evidence-carrying candidates."""

    def __init__(self) -> None:
        self._by_norm: dict[str, Candidate] = {}

    def add(self, raw: Optional[str], evidence: Evidence) -> None:
        norm = _norm(raw)
        if not norm or len(norm) > MAX_KEYWORD_CHARS:
            return
        if _CLASS_LABEL_RE.match(norm):
            return  # "Class - 21" is a label, not a keyword
        cand = self._by_norm.get(norm)
        if cand is None:
            cand = Candidate(keyword=re.sub(r"\s+", " ", raw or "").strip(),
                             keyword_norm=norm)
            self._by_norm[norm] = cand
        cand.evidence.append(evidence)

    def candidates(self) -> list[Candidate]:
        """Deterministic order: most evidence first, then keyword."""
        return sorted(self._by_norm.values(),
                      key=lambda c: (-len(c.evidence), c.keyword_norm))

    def __len__(self) -> int:
        return len(self._by_norm)


# ---------------------------------------------------------------------------
# YouTube autocomplete (public suggest endpoint)
# ---------------------------------------------------------------------------

class SuggestClient(Protocol):
    def suggestions(self, query: str) -> list[str]:
        ...


class RequestsSuggestClient:
    """YouTube autocomplete via the public suggest endpoint (no auth)."""

    ENDPOINT = "https://suggestqueries.google.com/complete/search"

    def __init__(self, timeout: int = 15) -> None:
        import requests  # type: ignore

        self._session = requests.Session()
        self._timeout = timeout

    def suggestions(self, query: str) -> list[str]:
        resp = self._session.get(
            self.ENDPOINT,
            params={"client": "firefox", "ds": "yt", "q": query, "hl": "en"},
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) "
                                   "AppleWebKit/537.36 seo-agent"},
            timeout=self._timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and len(data) > 1 and isinstance(data[1], list):
            return [str(s) for s in data[1]]
        return []


# Seed-query construction: deterministic, built from topic + config only.
_SEED_MODIFIERS = (
    "", " tricks", " questions", " in hindi", " one shot", " class",
    " full chapter", " ssc", " ssc cgl", " bank exam", " railway exam",
)


def build_seed_queries(topic: str, cfg: dict[str, Any],
                       teacher: Optional[str] = None) -> list[str]:
    """Seed queries for autocomplete: topic + modifiers/audience/teacher."""
    base = _norm(topic)
    seeds: list[str] = []

    def _add(q: str) -> None:
        q = _norm(q)
        if q and q not in seeds:
            seeds.append(q)

    for mod in _SEED_MODIFIERS:
        _add(base + mod)
    for audience in cfg.get("audience") or []:
        _add(f"{base} {_norm(audience)}")
    if teacher:
        _add(f"{base} by {_norm(teacher)}")
    return seeds


# ---------------------------------------------------------------------------
# Channel intelligence (the channel's own titles + tags)
# ---------------------------------------------------------------------------

class TagSource(Protocol):
    def list_video_tags(self, video_ids: list[str]) -> dict[str, list[str]]:
        ...


class RequestsTagClient(RequestsYouTubeClient):
    """Adds own-video tag reads to the Step 1 requests client.

    A video's tags are only visible to its owner (§8) — this uses the
    channel's own read-only token on the channel's own videos.
    """

    def list_video_tags(self, video_ids: list[str]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for i in range(0, len(video_ids), 50):
            batch = video_ids[i:i + 50]
            if not batch:
                continue
            resp = self._get("videos", {"part": "snippet",
                                        "id": ",".join(batch)})
            for item in resp.get("items", []):
                out[item["id"]] = list(
                    item.get("snippet", {}).get("tags") or [])
        return out


class ChannelIntelligence:
    """The channel's own proven phrases/tags for one topic (DESIGN §1.4)."""

    def __init__(self, cfg: dict[str, Any], videos: list[dict[str, Any]],
                 tag_source: Optional[TagSource] = None,
                 tag_video_limit: int = 100) -> None:
        self.cfg = cfg
        self.videos = videos
        self.tag_source = tag_source
        self.tag_video_limit = tag_video_limit

    def teacher(self) -> Optional[str]:
        """Most common 'By <Teacher>' name across the channel's titles."""
        names = Counter()
        for video in self.videos:
            fmt = parse_title_format(video.get("title"))
            if fmt.teacher:
                names[fmt.teacher] += 1
        return names.most_common(1)[0][0] if names else None

    def same_topic_videos(self, topic: str) -> list[dict[str, Any]]:
        out = []
        for video in self.videos:
            result = detect_topic(video.get("title"), self.cfg)
            if result.status == "detected" and result.topic == topic:
                out.append(video)
        return out

    def add_title_phrases(self, pool: CandidatePool, topic: str) -> int:
        """Phrases from same-topic titles (e.g. 'percentage by gagan
        pratap'), each evidenced with how many videos use it."""
        counts: Counter[str] = Counter()
        examples: dict[str, str] = {}
        for video in self.same_topic_videos(topic):
            fmt = parse_title_format(video.get("title"))
            phrases = set()
            for segment in fmt.segments:
                phrase = re.sub(r"\s+playlist$", "", _norm(segment))
                if phrase and not _CLASS_LABEL_RE.match(phrase):
                    phrases.add(phrase)
            for phrase in phrases:  # count videos, not segments
                counts[phrase] += 1
                examples.setdefault(phrase, video["video_id"])
        added = 0
        for phrase, count in counts.most_common():
            pool.add(phrase, Evidence(
                source=SOURCE_CHANNEL_TITLE, raw=phrase,
                detail={"video_count": count,
                        "example_video_id": examples[phrase]}))
            added += 1
        return added

    def add_tags(self, pool: CandidatePool, topic: str) -> int:
        """Tags actually used on the channel's own same-topic videos."""
        if self.tag_source is None:
            return 0
        videos = self.same_topic_videos(topic)[: self.tag_video_limit]
        if not videos:
            return 0
        tags_by_video = self.tag_source.list_video_tags(
            [v["video_id"] for v in videos])
        counts: Counter[str] = Counter()
        examples: dict[str, list[str]] = {}
        for video_id, tags in tags_by_video.items():
            for tag in tags:
                norm = _norm(tag)
                if not norm:
                    continue
                counts[norm] += 1
                ids = examples.setdefault(norm, [])
                if video_id not in ids and len(ids) < 3:
                    ids.append(video_id)
        added = 0
        for tag_norm, count in counts.most_common():
            pool.add(tag_norm, Evidence(
                source=SOURCE_CHANNEL_TAGS, raw=tag_norm,
                detail={"frequency": count,
                        "example_video_ids": examples[tag_norm]}))
            added += 1
        return added


# ---------------------------------------------------------------------------
# Research engine — gathers the candidate pool for one topic
# ---------------------------------------------------------------------------

RELATED_LIMIT = 5  # depth-2 expansions ("searches related to")


class ResearchEngine:
    def __init__(self, cfg: dict[str, Any], suggest: SuggestClient,
                 intelligence: Optional[ChannelIntelligence] = None) -> None:
        self.cfg = cfg
        self.suggest = suggest
        self.intelligence = intelligence

    def gather(self, topic: str,
               teacher: Optional[str] = None) -> list[Candidate]:
        pool = CandidatePool()
        if teacher is None and self.intelligence is not None:
            teacher = self.intelligence.teacher()
        seeds = build_seed_queries(topic, self.cfg, teacher)

        # Level 1: autocomplete for every seed.
        first_level: list[tuple[str, str]] = []  # (suggestion, seed)
        for seed in seeds:
            for rank, suggestion in enumerate(self.suggest.suggestions(seed)):
                pool.add(suggestion, Evidence(
                    source=SOURCE_AUTOCOMPLETE, raw=suggestion, seed=seed,
                    detail={"rank": rank}))
                first_level.append((suggestion, seed))

        # Level 2: related searches — expand the strongest topic-bearing
        # suggestions (they are what YouTube itself relates to the topic).
        head = _norm(topic).split(" ")[0]
        related_parents: list[tuple[str, str]] = []
        for suggestion, seed in first_level:
            norm = _norm(suggestion)
            if (head in norm and norm not in seeds
                    and norm not in [p for p, _ in related_parents]):
                related_parents.append((norm, seed))
            if len(related_parents) >= RELATED_LIMIT:
                break
        for parent, via_seed in related_parents:
            for rank, suggestion in enumerate(self.suggest.suggestions(parent)):
                pool.add(suggestion, Evidence(
                    source=SOURCE_RELATED, raw=suggestion, seed=parent,
                    detail={"rank": rank, "via_seed": via_seed}))

        # Channel intelligence: the channel's own proven phrases + tags.
        if self.intelligence is not None:
            self.intelligence.add_title_phrases(pool, topic)
            self.intelligence.add_tags(pool, topic)

        return pool.candidates()


# ---------------------------------------------------------------------------
# Persistence — Step 2 tables in the same SQLite DB (Step 1 tables intact)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_topics (
    job_id         INTEGER PRIMARY KEY,
    channel_key    TEXT NOT NULL,
    video_id       TEXT NOT NULL,
    status         TEXT NOT NULL,
    topic          TEXT,
    matched_topics TEXT,
    class_number   INTEGER,
    chapter_phrase TEXT,
    teacher        TEXT,
    needs_review   INTEGER NOT NULL DEFAULT 0,
    reason         TEXT,
    evidence       TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS keyword_candidates (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id       INTEGER NOT NULL,
    channel_key  TEXT NOT NULL,
    video_id     TEXT NOT NULL,
    topic        TEXT NOT NULL,
    keyword      TEXT NOT NULL,
    keyword_norm TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE (job_id, keyword_norm)
);
CREATE TABLE IF NOT EXISTS candidate_evidence (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id INTEGER NOT NULL REFERENCES keyword_candidates(id),
    source       TEXT NOT NULL,
    seed         TEXT,
    raw          TEXT NOT NULL,
    detail       TEXT,
    at           TEXT NOT NULL
);
"""


class ResearchStore:
    """SQLite persistence for topic results + candidates (same DB file)."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def save_topic(self, job: dict[str, Any], result: TopicResult) -> None:
        now = _utcnow()
        data = result.to_dict()
        self.conn.execute(
            "INSERT INTO job_topics (job_id, channel_key, video_id, status,"
            " topic, matched_topics, class_number, chapter_phrase, teacher,"
            " needs_review, reason, evidence, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(job_id) DO UPDATE SET status=excluded.status,"
            " topic=excluded.topic, matched_topics=excluded.matched_topics,"
            " class_number=excluded.class_number,"
            " chapter_phrase=excluded.chapter_phrase,"
            " teacher=excluded.teacher, needs_review=excluded.needs_review,"
            " reason=excluded.reason, evidence=excluded.evidence,"
            " updated_at=excluded.updated_at",
            (job["job_id"], job["channel_key"], job["video_id"],
             result.status, result.topic,
             json.dumps(data["matched_topics"]),
             data["class_number"], data["chapter_phrase"], data["teacher"],
             1 if result.needs_review else 0, result.reason,
             json.dumps(data["evidence"], ensure_ascii=False), now, now),
        )
        self.conn.commit()

    def replace_candidates(self, job: dict[str, Any], topic: str,
                           candidates: list[Candidate]) -> int:
        """Replace a job's candidate set (re-runs refresh, never pile up)."""
        job_id = job["job_id"]
        old = [r["id"] for r in self.conn.execute(
            "SELECT id FROM keyword_candidates WHERE job_id = ?", (job_id,))]
        for cid in old:
            self.conn.execute(
                "DELETE FROM candidate_evidence WHERE candidate_id = ?", (cid,))
        self.conn.execute(
            "DELETE FROM keyword_candidates WHERE job_id = ?", (job_id,))
        now = _utcnow()
        for cand in candidates:
            cur = self.conn.execute(
                "INSERT INTO keyword_candidates (job_id, channel_key,"
                " video_id, topic, keyword, keyword_norm, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (job_id, job["channel_key"], job["video_id"], topic,
                 cand.keyword, cand.keyword_norm, now),
            )
            cid = cur.lastrowid
            for ev in cand.evidence:
                self.conn.execute(
                    "INSERT INTO candidate_evidence (candidate_id, source,"
                    " seed, raw, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
                    (cid, ev.source, ev.seed, ev.raw,
                     json.dumps(ev.detail, ensure_ascii=False), now),
                )
        self.conn.commit()
        return len(candidates)

    def get_topic(self, channel_key: str,
                  video_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM job_topics WHERE channel_key = ? AND video_id = ?",
            (channel_key, video_id)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["matched_topics"] = json.loads(out["matched_topics"] or "[]")
        out["evidence"] = json.loads(out["evidence"] or "{}")
        out["needs_review"] = bool(out["needs_review"])
        return out

    def list_candidates(self, channel_key: str,
                        video_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM keyword_candidates WHERE channel_key = ?"
            " AND video_id = ? ORDER BY keyword_norm",
            (channel_key, video_id)).fetchall()
        out = []
        for row in rows:
            cand = dict(row)
            cand["evidence"] = [
                {"source": e["source"], "seed": e["seed"], "raw": e["raw"],
                 "detail": json.loads(e["detail"] or "{}")}
                for e in self.conn.execute(
                    "SELECT * FROM candidate_evidence WHERE candidate_id = ?"
                    " ORDER BY id", (row["id"],))
            ]
            cand["evidence_count"] = len(cand["evidence"])
            cand["sources"] = sorted({e["source"] for e in cand["evidence"]})
            out.append(cand)
        out.sort(key=lambda c: (-c["evidence_count"], c["keyword_norm"]))
        return out


# ---------------------------------------------------------------------------
# Pipeline — DETECTED -> WAITING -> ANALYZING -> RESEARCHING
# ---------------------------------------------------------------------------

_CHAIN = ("DETECTED", "WAITING", "ANALYZING", "RESEARCHING")
_LATER_STATES = ("SCORING", "GENERATING", "VALIDATING",
                 "APPROVAL_PENDING", "APPLYING", "VERIFIED")


class Step2Pipeline:
    def __init__(self, cfg: dict[str, Any], registry: VideoRegistry,
                 store: ResearchStore, engine: ResearchEngine) -> None:
        self.cfg = cfg
        self.channel_key = cfg["channel_key"]
        self.registry = registry
        self.store = store
        self.engine = engine

    def _advance_to(self, video_id: str, target: str, note: str) -> dict[str, Any]:
        """Move the job one legal transition at a time up to ``target``."""
        job = self.registry.get_job(self.channel_key, video_id)
        if job is None:
            raise Step2Error(f"no job for video {video_id}")
        while job["state"] != target:
            idx = _CHAIN.index(job["state"])
            nxt = _CHAIN[idx + 1]
            job = self.registry.transition_job(
                self.channel_key, video_id, nxt,
                note=note if nxt == target else "step2 pipeline")
        return job

    def run(self, video_id: str,
            topic_override: Optional[str] = None) -> dict[str, Any]:
        video = self.registry.get_video_record(self.channel_key, video_id)
        if video is None:
            raise Step2Error(
                f"video {video_id} is not in the registry for channel "
                f"{self.channel_key} — run the Upload Watcher first")
        job = self.registry.ensure_job(self.channel_key, video,
                                       origin="manual")
        state = job["state"]

        if state in _LATER_STATES:
            raise Step2Error(
                f"job for {video_id} is already in state {state} "
                "(past Step 2) — refusing to move it backwards")
        if state == "FAILED":
            if not topic_override:
                return {"video_id": video_id, "outcome": "failed",
                        "job_state": "FAILED", "error": job.get("error"),
                        "hint": "resolve the problem, then re-run with "
                                "--topic <TOPIC> to requeue"}
            # Legal requeue: FAILED -> DETECTED, then the chain runs.
            job = self.registry.transition_job(
                self.channel_key, video_id, "DETECTED",
                note="step2 requeue with human topic override")
            state = "DETECTED"

        summary: dict[str, Any] = {"video_id": video_id,
                                   "title": video.get("title")}

        if state != "RESEARCHING":
            # Advance stepwise, tolerating a job left mid-chain by an
            # earlier crashed run (e.g. already ANALYZING).
            if state == "DETECTED":
                self._advance_to(video_id, "WAITING", "step2: intake")
            job = self._advance_to(video_id, "ANALYZING",
                                   "step2: topic detection")
            result = detect_topic(video.get("title"), self.cfg,
                                  override=topic_override)
            self.store.save_topic(job, result)
            summary["topic"] = result.to_dict()
            if result.needs_review:
                self.registry.transition_job(
                    self.channel_key, video_id, "FAILED",
                    note="step2: topic needs review",
                    error=f"needs_review: {result.reason}")
                summary.update({"outcome": "needs_review",
                                "job_state": "FAILED"})
                return summary
            job = self._advance_to(video_id, "RESEARCHING",
                                   "step2: research")
        else:
            # Already researched once: refresh topic + candidates in place.
            result = detect_topic(video.get("title"), self.cfg,
                                  override=topic_override)
            self.store.save_topic(job, result)
            summary["topic"] = result.to_dict()
            if result.needs_review or not result.topic:
                summary.update({"outcome": "needs_review",
                                "job_state": state})
                return summary

        candidates = self.engine.gather(
            result.topic, teacher=result.title_format.teacher)
        count = self.store.replace_candidates(job, result.topic, candidates)
        by_source: Counter[str] = Counter()
        for cand in candidates:
            for source in cand.sources:
                by_source[source] += 1
        summary.update({
            "outcome": "researched",
            "job_state": "RESEARCHING",
            "topic_name": result.topic,
            "candidate_count": count,
            "candidates_by_source": dict(by_source),
            "multi_source_candidates": sum(
                1 for c in candidates if len(c.sources) > 1),
        })
        return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_engine(cfg: dict[str, Any], registry: VideoRegistry,
                 creds: Any = None) -> ResearchEngine:
    tag_source: Optional[TagSource] = None
    if creds is not None:
        tag_source = RequestsTagClient(creds)
    intelligence = ChannelIntelligence(
        cfg, registry.list_videos(cfg["channel_key"]), tag_source=tag_source)
    return ResearchEngine(cfg, RequestsSuggestClient(), intelligence)


def _print_show(cfg: dict[str, Any], registry: VideoRegistry,
                store: ResearchStore, video_id: str) -> int:
    video = registry.get_video_record(cfg["channel_key"], video_id)
    if video is None:
        print(f"ERROR: video {video_id} is not in the registry",
              file=sys.stderr)
        return 2
    job = registry.get_job(cfg["channel_key"], video_id)
    print(f"Video:   {video_id}")
    print(f"Title:   {video.get('title')}")
    print(f"Job:     {job['state'] if job else '(no job)'}")
    topic = store.get_topic(cfg["channel_key"], video_id)
    if topic is None:
        print("Topic:   (Step 2 has not run for this video)")
        return 0
    print(f"Topic:   status={topic['status']} topic={topic['topic']} "
          f"class={topic['class_number']} needs_review={topic['needs_review']}")
    print(f"Reason:  {topic['reason']}")
    candidates = store.list_candidates(cfg["channel_key"], video_id)
    by_source: Counter[str] = Counter()
    for cand in candidates:
        for source in cand["sources"]:
            by_source[source] += 1
    print(f"\nCandidates: {len(candidates)} "
          f"(by source: {dict(by_source)})")
    for cand in candidates:
        print(f"  [{cand['evidence_count']:>2} ev] {cand['keyword']} "
              f"— {', '.join(cand['sources'])}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="research",
        description="Step 2 — Topic Detection + Research Foundation "
                    "(DESIGN-CHATGPT-v2.md)")
    parser.add_argument("--channel", default="gagan_fan_club",
                        help="channel key (config file name in config/channels/)")
    parser.add_argument("--db", default=None,
                        help="override SQLite database path")
    parser.add_argument("--topic", default=None, metavar="TOPIC",
                        help="human topic override for --run "
                             "(rescues a needs-review job)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", metavar="VIDEO_ID",
                      help="run Step 2 for one video (DETECTED -> RESEARCHING)")
    mode.add_argument("--show", metavar="VIDEO_ID",
                      help="show the stored topic + candidates for one video")
    args = parser.parse_args(argv)

    cm = ChannelManager()
    try:
        cfg = cm.load(args.channel)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    db_path = args.db or cfg["_paths"]["database_file"]
    registry = VideoRegistry(db_path)
    store = ResearchStore(db_path)
    try:
        if args.show:
            return _print_show(cfg, registry, store, args.show)
        # --run needs the suggest endpoint + (for own tags) the token.
        creds = None
        try:
            creds = build_credentials(cfg)
        except (AuthRequiredError, AuthSetupError) as exc:
            print(f"note: own-tag source disabled ({exc})", file=sys.stderr)
        engine = build_engine(cfg, registry, creds=creds)
        pipeline = Step2Pipeline(cfg, registry, store, engine)
        summary = pipeline.run(args.run, topic_override=args.topic)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if summary["outcome"] in ("researched",) else 1
    except (Step2Error, StateTransitionError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
        registry.close()


if __name__ == "__main__":
    raise SystemExit(main())
