"""Competitor Intelligence — top topical competitor videos + evidence.

Part of BUILD STEP 3 (see DESIGN-CHATGPT-v2.md §1.4, §6 Step 3, §8).

For a job's detected topic this module finds the top ~20 competing
videos on YouTube and records per-video evidence: title, channel,
publish date, view count, **views/day velocity**, and like/comment
counts where the API returns them.

"Topical" is enforced, not assumed: ``search.list`` ordered by views
returns global-viral noise for broad topics (a "1-100 Percent" noodle
challenge out-views every SSC Percentage class), so a video qualifies
as a competitor only if (a) a niche query (topic + the channel's
audience, from config) returned it, or (b) its title/tags contain the
topic AND a niche signal (config audience/niche tokens, e.g. 'ssc',
'math', 'hindi'). The filter is deterministic and config-driven; the
qualifying set is then ranked by views and cut to the top 20.

Honesty rules (DESIGN §8 — non-negotiable here):
  * Competitor **tags are recorded only when the API actually returns
    them** in ``videos.list`` snippet data. When it returns none, the
    record stores ``tags = NULL`` / ``tags_available = 0`` — tags are
    NEVER fabricated, guessed, or inferred from titles.
  * The channel's OWN videos are excluded — they are Channel
    Intelligence (Step 2), not competitors.

Quota discipline (DESIGN §8): ``search.list`` costs 100 units per call,
so harvests are **cached per (channel, topic) in SQLite** and reused
for ``CACHE_TTL_HOURS``; repeat jobs on the same topic make no new
search calls. Every harvest records the quota units it consumed.

State machine wiring (DESIGN §1.3): competitor evidence attaches to a
job **while it is in RESEARCHING** — the machine defines no transition
for this step (RESEARCHING -> SCORING belongs to Step 4), so attaching
evidence never moves the job. Links are persisted in
``job_competitor_evidence`` so Step 4's CompetitorEvidence component
can be audited back to the raw records.

This module NEVER writes to YouTube and never touches visibility.

CLI:
  python -m agents.competitors --run VIDEO_ID   [--channel KEY] [--refresh]
  python -m agents.competitors --run-topic TOPIC [--channel KEY] [--refresh]
  python -m agents.competitors --show VIDEO_ID  [--channel KEY]
  python -m agents.competitors --show-topic TOPIC [--channel KEY]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Protocol

try:  # package import (python -m agents.competitors)
    from .channel_manager import ChannelManager, ConfigError
    from .research import ResearchStore
    from .upload_watcher import (
        AuthRequiredError,
        AuthSetupError,
        RequestsYouTubeClient,
        VideoRegistry,
        build_credentials,
    )
except ImportError:  # direct script execution
    from channel_manager import ChannelManager, ConfigError  # type: ignore
    from research import ResearchStore  # type: ignore
    from upload_watcher import (  # type: ignore
        AuthRequiredError,
        AuthSetupError,
        RequestsYouTubeClient,
        VideoRegistry,
        build_credentials,
    )


class Step3Error(RuntimeError):
    """A Step 3 run cannot proceed (no topic yet, job in wrong state...)."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utcnow_iso() -> str:
    return _utcnow().isoformat(timespec="seconds")


def _norm(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


# Quota costs (YouTube Data API v3, DESIGN §8) and harvest shape.
SEARCH_LIST_QUOTA_UNITS = 100
VIDEOS_LIST_QUOTA_UNITS = 1
TOP_N = 20                    # competitor set size per topic
SEARCH_RESULTS_PER_QUERY = 50
CACHE_TTL_HOURS = 24          # per-topic harvest reuse window


# ---------------------------------------------------------------------------
# Competitor records
# ---------------------------------------------------------------------------

@dataclass
class CompetitorVideo:
    video_id: str
    title: Optional[str] = None
    channel_id: Optional[str] = None
    channel_title: Optional[str] = None
    published_at: Optional[str] = None
    description: Optional[str] = None
    view_count: Optional[int] = None
    like_count: Optional[int] = None
    comment_count: Optional[int] = None
    # Tags EXACTLY as the API returned them. None = the API returned no
    # tags for this video (not owner-visible / none set) — never filled
    # in by guessing (DESIGN §8).
    tags: Optional[list[str]] = None
    views_per_day: Optional[float] = None  # computed at harvest time

    @property
    def tags_available(self) -> bool:
        return self.tags is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "channel_id": self.channel_id,
            "channel_title": self.channel_title,
            "published_at": self.published_at,
            "view_count": self.view_count,
            "like_count": self.like_count,
            "comment_count": self.comment_count,
            "views_per_day": self.views_per_day,
            "tags_available": self.tags_available,
            "tags": self.tags,
        }


def compute_views_per_day(view_count: Optional[int],
                          published_at: Optional[str],
                          now: datetime) -> Optional[float]:
    """Views/day velocity: total views over the video's age in days.

    Age is floored at 1 day so a brand-new video's velocity is its
    view count, never an explosive fraction. Returns None when the
    inputs are missing (velocity unknown — recorded as unknown, not 0).
    """
    if view_count is None or not published_at:
        return None
    try:
        published = datetime.fromisoformat(
            published_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    age_days = (now - published).total_seconds() / 86400.0
    return round(view_count / max(1.0, age_days), 2)


def build_search_queries(topic: str, cfg: dict[str, Any]) -> list[str]:
    """Deterministic search queries for a topic: the bare topic plus
    the topic + the channel's primary audience (config-driven)."""
    queries: list[str] = []
    base = re.sub(r"\s+", " ", (topic or "")).strip()
    if base:
        queries.append(base)
    audience = cfg.get("audience") or []
    if audience:
        q = f"{base} {_norm(audience[0])}"
        if q and q not in [_norm(x) for x in queries]:
            queries.append(q)
    return queries


def topic_variants(topic: str) -> list[str]:
    """Searchable forms of a topic: the full phrase and its head word
    (substring matching means 'percentage' also hits 'percentages')."""
    norm = _norm(topic)
    variants = [norm] if norm else []
    head = norm.split(" ")[0] if norm else ""
    if head and head not in variants:
        variants.append(head)
    return variants


#: Generic education signals that mark a video as belonging to this
#: channel's competitive-exam maths niche ('math' substring-matches
#: maths / mathematics; 'hindi' is the channel's teaching language).
_GENERIC_SIGNALS = ("math", "hindi")


def niche_signals(cfg: dict[str, Any]) -> list[str]:
    """Tokens that mark a video as part of the channel's niche:
    config audience tokens + config niche tokens + generic signals."""
    signals = set(_GENERIC_SIGNALS)
    for entry in cfg.get("audience") or []:
        for tok in re.split(r"[^a-z0-9]+", _norm(entry)):
            if len(tok) >= 3:
                signals.add(tok)
    for tok in re.split(r"[^a-z0-9]+", _norm(cfg.get("niche"))):
        if len(tok) >= 3:
            signals.add(tok)
    return sorted(signals)


def is_topical(video: CompetitorVideo, variants: list[str],
               signals: list[str], via_niche_query: bool) -> bool:
    """Deterministic topicality test for one candidate video.

    A video returned by a niche query (topic + audience) is topical by
    provenance — YouTube matched it to the niche query itself. Any
    other video must show the topic AND a niche signal in its title or
    its API-returned tags.
    """
    if via_niche_query:
        return True
    text = _norm(" ".join([video.title or ""] + list(video.tags or [])))
    return (any(v in text for v in variants)
            and any(s in text for s in signals))


# ---------------------------------------------------------------------------
# Data API access (requests-based — see upload_watcher for why)
# ---------------------------------------------------------------------------

class CompetitorSource(Protocol):
    """Minimal surface the engine needs (easy to fake in tests).

    Implementations track the quota they consume in ``quota_units``.
    """

    quota_units: int

    def search_video_ids(self, query: str, max_results: int) -> list[str]:
        ...

    def get_video_details(self, video_ids: list[str]) -> list[CompetitorVideo]:
        ...


class RequestsCompetitorClient(RequestsYouTubeClient):
    """search.list + videos.list over the Step 1 requests client."""

    def __init__(self, credentials: Any) -> None:
        super().__init__(credentials)
        self.quota_units = 0

    def search_video_ids(self, query: str, max_results: int) -> list[str]:
        resp = self._get("search", {
            "part": "snippet", "type": "video", "order": "viewCount",
            "q": query, "maxResults": max_results,
        })
        self.quota_units += SEARCH_LIST_QUOTA_UNITS
        ids: list[str] = []
        for item in resp.get("items", []):
            video_id = (item.get("id") or {}).get("videoId")
            if video_id and video_id not in ids:
                ids.append(video_id)
        return ids

    def get_video_details(self, video_ids: list[str]) -> list[CompetitorVideo]:
        out: list[CompetitorVideo] = []
        for i in range(0, len(video_ids), 50):
            batch = video_ids[i:i + 50]
            if not batch:
                continue
            resp = self._get("videos", {
                "part": "snippet,statistics", "id": ",".join(batch)})
            self.quota_units += VIDEOS_LIST_QUOTA_UNITS
            for item in resp.get("items", []):
                snippet = item.get("snippet", {})
                stats = item.get("statistics", {})

                def _count(key: str) -> Optional[int]:
                    raw = stats.get(key)
                    try:
                        return int(raw) if raw is not None else None
                    except (TypeError, ValueError):
                        return None

                # Tags: record EXACTLY what the API returned. A missing
                # 'tags' key means "not returned" -> None (unavailable),
                # which is different from an empty list the API sent.
                tags = snippet.get("tags")
                out.append(CompetitorVideo(
                    video_id=item["id"],
                    title=snippet.get("title"),
                    channel_id=snippet.get("channelId"),
                    channel_title=snippet.get("channelTitle"),
                    published_at=snippet.get("publishedAt"),
                    description=snippet.get("description"),
                    view_count=_count("viewCount"),
                    like_count=_count("likeCount"),
                    comment_count=_count("commentCount"),
                    tags=list(tags) if tags is not None else None,
                ))
        return out


# ---------------------------------------------------------------------------
# Persistence — Step 3 tables in the same SQLite DB (Step 1-2 tables intact)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS competitor_cache (
    channel_key TEXT NOT NULL,
    topic       TEXT NOT NULL,
    topic_norm  TEXT NOT NULL,
    queries     TEXT NOT NULL,
    video_ids   TEXT NOT NULL,
    quota_units INTEGER NOT NULL DEFAULT 0,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (channel_key, topic_norm)
);
CREATE TABLE IF NOT EXISTS competitor_videos (
    video_id       TEXT PRIMARY KEY,
    title          TEXT,
    channel_id     TEXT,
    channel_title  TEXT,
    published_at   TEXT,
    description    TEXT,
    view_count     INTEGER,
    like_count     INTEGER,
    comment_count  INTEGER,
    tags           TEXT,
    tags_available INTEGER NOT NULL DEFAULT 0,
    fetched_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS competitor_topic_videos (
    channel_key   TEXT NOT NULL,
    topic_norm    TEXT NOT NULL,
    video_id      TEXT NOT NULL,
    rank          INTEGER NOT NULL,
    views_per_day REAL,
    PRIMARY KEY (channel_key, topic_norm, video_id)
);
CREATE TABLE IF NOT EXISTS job_competitor_evidence (
    job_id              INTEGER NOT NULL,
    channel_key         TEXT NOT NULL,
    video_id            TEXT NOT NULL,
    topic               TEXT NOT NULL,
    competitor_video_id TEXT NOT NULL,
    rank                INTEGER NOT NULL,
    linked_at           TEXT NOT NULL,
    PRIMARY KEY (job_id, competitor_video_id)
);
"""


class CompetitorStore:
    """SQLite persistence for competitor harvests + job links."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- cache ---------------------------------------------------------------
    def get_cache(self, channel_key: str,
                  topic_norm: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM competitor_cache WHERE channel_key = ?"
            " AND topic_norm = ?", (channel_key, topic_norm)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["queries"] = json.loads(out["queries"] or "[]")
        out["video_ids"] = json.loads(out["video_ids"] or "[]")
        return out

    def save_harvest(self, channel_key: str, topic: str,
                     queries: list[str], ranked: list[CompetitorVideo],
                     quota_units: int) -> None:
        """Persist one harvest: video records, topic ranking, cache row."""
        now = _utcnow_iso()
        topic_norm = _norm(topic)
        for video in ranked:
            self.conn.execute(
                "INSERT INTO competitor_videos (video_id, title,"
                " channel_id, channel_title, published_at, description,"
                " view_count, like_count, comment_count, tags,"
                " tags_available, fetched_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(video_id) DO UPDATE SET"
                " title=excluded.title, channel_id=excluded.channel_id,"
                " channel_title=excluded.channel_title,"
                " published_at=excluded.published_at,"
                " description=excluded.description,"
                " view_count=excluded.view_count,"
                " like_count=excluded.like_count,"
                " comment_count=excluded.comment_count,"
                " tags=excluded.tags,"
                " tags_available=excluded.tags_available,"
                " fetched_at=excluded.fetched_at",
                (video.video_id, video.title, video.channel_id,
                 video.channel_title, video.published_at, video.description,
                 video.view_count, video.like_count, video.comment_count,
                 json.dumps(video.tags, ensure_ascii=False)
                 if video.tags is not None else None,
                 1 if video.tags_available else 0, now),
            )
        self.conn.execute(
            "DELETE FROM competitor_topic_videos WHERE channel_key = ?"
            " AND topic_norm = ?", (channel_key, topic_norm))
        for rank, video in enumerate(ranked, start=1):
            self.conn.execute(
                "INSERT INTO competitor_topic_videos (channel_key,"
                " topic_norm, video_id, rank, views_per_day)"
                " VALUES (?, ?, ?, ?, ?)",
                (channel_key, topic_norm, video.video_id, rank,
                 video.views_per_day),
            )
        self.conn.execute(
            "INSERT INTO competitor_cache (channel_key, topic, topic_norm,"
            " queries, video_ids, quota_units, fetched_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(channel_key, topic_norm) DO UPDATE SET"
            " topic=excluded.topic, queries=excluded.queries,"
            " video_ids=excluded.video_ids,"
            " quota_units=excluded.quota_units,"
            " fetched_at=excluded.fetched_at",
            (channel_key, topic, topic_norm,
             json.dumps(queries, ensure_ascii=False),
             json.dumps([v.video_id for v in ranked], ensure_ascii=False),
             quota_units, now),
        )
        self.conn.commit()

    # -- reads -----------------------------------------------------------------
    def list_topic_videos(self, channel_key: str,
                          topic: str) -> list[dict[str, Any]]:
        """The stored top-N for a topic, rank order, with video records."""
        rows = self.conn.execute(
            "SELECT t.rank, t.views_per_day, v.*"
            " FROM competitor_topic_videos t"
            " JOIN competitor_videos v ON v.video_id = t.video_id"
            " WHERE t.channel_key = ? AND t.topic_norm = ?"
            " ORDER BY t.rank", (channel_key, _norm(topic))).fetchall()
        out = []
        for row in rows:
            rec = dict(row)
            rec["tags"] = (json.loads(rec["tags"])
                           if rec["tags"] is not None else None)
            rec["tags_available"] = bool(rec["tags_available"])
            out.append(rec)
        return out

    def link_job(self, job: dict[str, Any], topic: str,
                 ranked: list[dict[str, Any]]) -> int:
        """Record which competitor videos evidence one job's topic."""
        now = _utcnow_iso()
        self.conn.execute(
            "DELETE FROM job_competitor_evidence WHERE job_id = ?",
            (job["job_id"],))
        for rec in ranked:
            self.conn.execute(
                "INSERT INTO job_competitor_evidence (job_id, channel_key,"
                " video_id, topic, competitor_video_id, rank, linked_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (job["job_id"], job["channel_key"], job["video_id"],
                 topic, rec["video_id"], rec["rank"], now),
            )
        self.conn.commit()
        return len(ranked)

    def list_job_evidence(self, channel_key: str,
                          video_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT e.rank, e.topic, e.linked_at, v.*"
            " FROM job_competitor_evidence e"
            " JOIN competitor_videos v"
            "   ON v.video_id = e.competitor_video_id"
            " WHERE e.channel_key = ? AND e.video_id = ?"
            " ORDER BY e.rank", (channel_key, video_id)).fetchall()
        out = []
        for row in rows:
            rec = dict(row)
            rec["tags"] = (json.loads(rec["tags"])
                           if rec["tags"] is not None else None)
            rec["tags_available"] = bool(rec["tags_available"])
            out.append(rec)
        return out

    def researching_jobs_for_topic(self, channel_key: str,
                                   topic: str) -> list[dict[str, Any]]:
        """Jobs in RESEARCHING whose stored topic is ``topic``."""
        rows = self.conn.execute(
            "SELECT j.* FROM jobs j"
            " JOIN job_topics t ON t.job_id = j.job_id"
            " WHERE j.channel_key = ? AND t.topic = ?"
            " AND j.state = 'RESEARCHING' ORDER BY j.job_id",
            (channel_key, topic)).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Engine — harvest (cached) + job attachment
# ---------------------------------------------------------------------------

@dataclass
class HarvestResult:
    topic: str
    queries: list[str] = field(default_factory=list)
    competitors: list[dict[str, Any]] = field(default_factory=list)
    from_cache: bool = False
    quota_units: int = 0
    fetched_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "queries": self.queries,
            "from_cache": self.from_cache,
            "quota_units": self.quota_units,
            "fetched_at": self.fetched_at,
            "competitor_count": len(self.competitors),
            "competitors": self.competitors,
        }


class CompetitorEngine:
    def __init__(self, cfg: dict[str, Any], store: CompetitorStore,
                 source: CompetitorSource,
                 cache_ttl_hours: int = CACHE_TTL_HOURS) -> None:
        self.cfg = cfg
        self.channel_key = cfg["channel_key"]
        self.store = store
        self.source = source
        self.cache_ttl = timedelta(hours=cache_ttl_hours)

    # -- harvest ---------------------------------------------------------------
    def _cache_fresh(self, cache: dict[str, Any], now: datetime) -> bool:
        try:
            fetched = datetime.fromisoformat(cache["fetched_at"])
        except (KeyError, ValueError):
            return False
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        return (now - fetched) < self.cache_ttl

    def harvest(self, topic: str, now: Optional[datetime] = None,
                refresh: bool = False) -> HarvestResult:
        """Top-N competitors for a topic, from cache when fresh.

        A cache hit makes NO API calls (quota_units = 0) — that is the
        whole point of the cache, and the tests assert it.
        """
        now = now or _utcnow()
        topic_norm = _norm(topic)
        if not topic_norm:
            raise Step3Error("empty topic")
        cache = self.store.get_cache(self.channel_key, topic_norm)
        if cache is not None and not refresh and self._cache_fresh(cache, now):
            return HarvestResult(
                topic=cache["topic"], queries=cache["queries"],
                competitors=self.store.list_topic_videos(
                    self.channel_key, topic),
                from_cache=True, quota_units=0,
                fetched_at=cache["fetched_at"])

        queries = build_search_queries(topic, self.cfg)
        units_before = self.source.quota_units
        seen: list[str] = []
        provenance: dict[str, set[int]] = {}  # video_id -> query indexes
        for q_index, query in enumerate(queries):
            for video_id in self.source.search_video_ids(
                    query, SEARCH_RESULTS_PER_QUERY):
                provenance.setdefault(video_id, set()).add(q_index)
                if video_id not in seen:
                    seen.append(video_id)
        details = self.source.get_video_details(seen)

        own_channel = self.cfg.get("channel_id")
        own_known = ChannelManager.channel_id_confirmed(self.cfg)
        variants = topic_variants(topic)
        signals = niche_signals(self.cfg)
        competitors: list[CompetitorVideo] = []
        for video in details:
            if own_known and video.channel_id == own_channel:
                continue  # own videos are channel intelligence, not rivals
            # Query 0 is the bare topic; any later query is a niche
            # (topic + audience) query and confers topicality.
            via_niche = any(i != 0 for i in provenance.get(video.video_id, set()))
            if not is_topical(video, variants, signals, via_niche):
                continue  # global-viral noise, not a topical competitor
            video.views_per_day = compute_views_per_day(
                video.view_count, video.published_at, now)
            competitors.append(video)
        # Rank: proven success first (total views), then current
        # velocity, then video_id — fully deterministic.
        competitors.sort(key=lambda v: (-(v.view_count or 0),
                                        -(v.views_per_day or 0.0),
                                        v.video_id))
        top = competitors[:TOP_N]
        quota = self.source.quota_units - units_before
        self.store.save_harvest(self.channel_key, topic, queries, top, quota)
        return HarvestResult(
            topic=topic, queries=queries,
            competitors=self.store.list_topic_videos(self.channel_key, topic),
            from_cache=False, quota_units=quota, fetched_at=_utcnow_iso())

    # -- pipeline attachment -----------------------------------------------------
    def attach_to_job(self, registry: VideoRegistry,
                      topics: ResearchStore, video_id: str,
                      now: Optional[datetime] = None,
                      refresh: bool = False) -> dict[str, Any]:
        """Harvest the job's topic and link the evidence to the job.

        The job must be in RESEARCHING with a stored topic (Step 2's
        output). The job's state is NOT changed — the state machine
        gives Step 3 no transition (DESIGN §1.3).
        """
        job = registry.get_job(self.channel_key, video_id)
        if job is None:
            raise Step3Error(
                f"no job for video {video_id} on channel "
                f"{self.channel_key} — run Steps 1-2 first")
        if job["state"] != "RESEARCHING":
            raise Step3Error(
                f"job for {video_id} is in state {job['state']} — "
                "competitor evidence attaches while RESEARCHING "
                "(run Step 2 first; later steps own later states)")
        topic_row = topics.get_topic(self.channel_key, video_id)
        if topic_row is None or not topic_row.get("topic"):
            raise Step3Error(
                f"no detected topic stored for video {video_id} — "
                "run Step 2 (agents.research --run) first")
        topic = topic_row["topic"]
        result = self.harvest(topic, now=now, refresh=refresh)
        ranked = self.store.list_topic_videos(self.channel_key, topic)
        linked = self.store.link_job(job, topic, ranked)
        return {
            "video_id": video_id,
            "job_state": job["state"],
            "topic": topic,
            "from_cache": result.from_cache,
            "quota_units": result.quota_units,
            "competitors_linked": linked,
            "competitors": ranked,
        }

    def attach_topic_jobs(self, registry: VideoRegistry, topic: str,
                          now: Optional[datetime] = None,
                          refresh: bool = False) -> dict[str, Any]:
        """Harvest once for a topic and link every RESEARCHING job on it."""
        result = self.harvest(topic, now=now, refresh=refresh)
        ranked = self.store.list_topic_videos(self.channel_key, topic)
        jobs = self.store.researching_jobs_for_topic(self.channel_key, topic)
        for job in jobs:
            self.store.link_job(job, topic, ranked)
        return {
            "topic": topic,
            "from_cache": result.from_cache,
            "quota_units": result.quota_units,
            "competitor_count": len(ranked),
            "jobs_linked": [j["video_id"] for j in jobs],
            "competitors": ranked,
        }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_table(records: list[dict[str, Any]]) -> None:
    if not records:
        print("  (no competitor records stored)")
        return
    for rec in records:
        views = rec.get("view_count")
        vpd = rec.get("views_per_day")
        tags = ("tags: " + ", ".join(rec["tags"][:5])
                + ("…" if len(rec["tags"]) > 5 else "")
                ) if rec.get("tags_available") else "tags: (not returned)"
        print(f"  #{rec['rank']:>2} {rec['video_id']}  "
              f"views={views if views is not None else '?':>10}  "
              f"views/day={vpd if vpd is not None else '?':>9}  "
              f"likes={rec.get('like_count')}  "
              f"comments={rec.get('comment_count')}  {tags}")
        print(f"      {rec.get('title')}  —  {rec.get('channel_title')} "
              f"({(rec.get('published_at') or '')[:10]})")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="competitors",
        description="Step 3 — Competitor Intelligence (DESIGN-CHATGPT-v2.md)")
    parser.add_argument("--channel", default="gagan_fan_club",
                        help="channel key (config file name in config/channels/)")
    parser.add_argument("--db", default=None,
                        help="override SQLite database path")
    parser.add_argument("--refresh", action="store_true",
                        help="ignore a fresh cache and re-harvest "
                             "(costs search.list quota)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", metavar="VIDEO_ID",
                      help="harvest the video's topic and link evidence "
                           "to its RESEARCHING job")
    mode.add_argument("--run-topic", metavar="TOPIC",
                      help="harvest a topic and link all RESEARCHING "
                           "jobs on it")
    mode.add_argument("--show", metavar="VIDEO_ID",
                      help="show competitor evidence linked to one video")
    mode.add_argument("--show-topic", metavar="TOPIC",
                      help="show the stored top-N for one topic")
    args = parser.parse_args(argv)

    cm = ChannelManager()
    try:
        cfg = cm.load(args.channel)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    db_path = args.db or cfg["_paths"]["database_file"]
    store = CompetitorStore(db_path)
    try:
        if args.show_topic:
            cache = store.get_cache(cfg["channel_key"], _norm(args.show_topic))
            records = store.list_topic_videos(cfg["channel_key"],
                                              args.show_topic)
            print(f"Topic: {args.show_topic}  "
                  f"({len(records)} competitors stored)")
            if cache:
                print(f"Harvested: {cache['fetched_at']}  "
                      f"queries={cache['queries']}  "
                      f"quota_units={cache['quota_units']}")
            _print_table(records)
            return 0
        if args.show:
            records = store.list_job_evidence(cfg["channel_key"], args.show)
            print(f"Video: {args.show}  "
                  f"({len(records)} competitor records linked)")
            _print_table(records)
            return 0

        # --run / --run-topic need the Data API (read-only token).
        try:
            creds = build_credentials(cfg)
        except (AuthRequiredError, AuthSetupError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        engine = CompetitorEngine(cfg, store, RequestsCompetitorClient(creds))
        if args.run_topic:
            summary = engine.attach_topic_jobs(
                VideoRegistry(db_path), args.run_topic,
                refresh=args.refresh)
        else:
            registry = VideoRegistry(db_path)
            try:
                summary = engine.attach_to_job(
                    registry, ResearchStore(db_path), args.run,
                    refresh=args.refresh)
            finally:
                registry.close()
        competitors = summary.pop("competitors", [])
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        print(f"\nTop {len(competitors)} competitors:")
        _print_table(competitors)
        return 0
    except Step3Error as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
