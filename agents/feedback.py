"""Performance Feedback — post-apply statistics snapshots (data only).

Part of BUILD STEP 7 (see DESIGN-CHATGPT-v2.md §6 Step 7, §8).

For every VERIFIED video (Step 6 applied + verified an SEO pack),
this module records how the video's public statistics evolve after
the apply:

  * a **baseline** snapshot at apply time (offset 0 days), then
  * follow-up snapshots at **+7, +14 and +30 days** after the apply.

Snapshots live in a new table ``video_feedback`` (Steps 1-6 tables
intact). The apply time is read from Step 6's own record — the
``publish_runs`` row with action='apply' / status='verified' (with
the job_events VERIFIED transition as fallback) — never guessed.

This module is **collection only**: nothing here ever writes to
YouTube or changes a video. What the numbers later teach the scorer
is a future design decision (DESIGN §8: scores are estimates; the
feedback loop exists so that decision has real data).

The Step 6 pre-apply snapshots store the video resource as read with
``part=snippet,status`` — they carry no ``statistics``, so the
baseline here is a dedicated statistics read (1 ``videos.list``
unit). For a video verified before Step 7 existed, the baseline is
simply collected on the first collector run after install (same day
as the apply for the first deployment) and its ``scheduled_for``
still records the true apply time, so the +7/+14/+30 schedule stays
anchored to the apply, not to the collection.

CLI:
  python -m agents.feedback --feedback-due [--channel KEY]
  python -m agents.feedback --collect      [--channel KEY]
  python -m agents.feedback --show VIDEO_ID [--channel KEY]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Protocol

try:  # package import (python -m agents.feedback)
    from .channel_manager import ChannelManager, ConfigError
    from .upload_watcher import (
        AuthRequiredError,
        AuthSetupError,
        RequestsYouTubeClient,
        VideoRegistry,
        build_credentials,
    )
except ImportError:  # direct script execution
    from channel_manager import ChannelManager, ConfigError  # type: ignore
    from upload_watcher import (  # type: ignore
        AuthRequiredError,
        AuthSetupError,
        RequestsYouTubeClient,
        VideoRegistry,
        build_credentials,
    )


class Step7FeedbackError(RuntimeError):
    """A feedback action cannot proceed."""


#: Snapshot schedule, in days after the verified apply. 0 = baseline.
FEEDBACK_OFFSETS_DAYS: tuple[int, ...] = (0, 7, 14, 30)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(text: Optional[str]) -> Optional[datetime]:
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Statistics source (owner token, read-only)
# ---------------------------------------------------------------------------

class StatsService(Protocol):
    """Minimal surface the collector needs (easy to fake in tests)."""

    def get_video_stats(self, video_id: str) -> Optional[dict[str, Any]]:
        """{'view_count', 'like_count', 'comment_count'} (values may be
        None when YouTube hides a count), or None if not found."""
        ...


class RequestsStatsClient(RequestsYouTubeClient):
    """videos.list part=statistics over the Step 1 requests client."""

    def get_video_stats(self, video_id: str) -> Optional[dict[str, Any]]:
        resp = self._get("videos", {"part": "statistics", "id": video_id})
        items = resp.get("items") or []
        if not items:
            return None
        stats = items[0].get("statistics") or {}

        def _count(key: str) -> Optional[int]:
            raw = stats.get(key)
            try:
                return int(raw) if raw is not None else None
            except (TypeError, ValueError):
                return None

        return {"view_count": _count("viewCount"),
                "like_count": _count("likeCount"),
                "comment_count": _count("commentCount")}


# ---------------------------------------------------------------------------
# Persistence — Step 7 feedback table in the same SQLite DB
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS video_feedback (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER NOT NULL,
    channel_key   TEXT NOT NULL,
    video_id      TEXT NOT NULL,
    offset_days   INTEGER NOT NULL,
    scheduled_for TEXT NOT NULL,
    collected_at  TEXT NOT NULL,
    view_count    INTEGER,
    like_count    INTEGER,
    comment_count INTEGER,
    UNIQUE (job_id, offset_days)
);
"""


class FeedbackStore:
    """SQLite persistence for feedback snapshots (same DB file).

    Also reads Step 6's apply record (``publish_runs`` / ``job_events``)
    from the same database to anchor the schedule — those tables are
    only read here, never written.
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def _has_table(self, name: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
            (name,)).fetchone() is not None

    # -- apply-time anchor ---------------------------------------------------
    def apply_time(self, channel_key: str,
                   video_id: str) -> Optional[datetime]:
        """When Step 6's apply for this video was verified.

        Primary source: the latest publish_runs row with
        action='apply' AND status='verified'. Fallback: the
        job_events transition into VERIFIED. None when neither exists
        (the video was not applied through Step 6).
        """
        if self._has_table("publish_runs"):
            row = self.conn.execute(
                "SELECT created_at FROM publish_runs WHERE channel_key = ?"
                " AND video_id = ? AND action = 'apply'"
                " AND status = 'verified' ORDER BY id DESC LIMIT 1",
                (channel_key, video_id)).fetchone()
            if row is not None:
                return _parse_iso(row["created_at"])
        if self._has_table("job_events") and self._has_table("jobs"):
            row = self.conn.execute(
                "SELECT e.at FROM job_events e JOIN jobs j"
                " ON j.job_id = e.job_id WHERE j.channel_key = ?"
                " AND j.video_id = ? AND e.to_state = 'VERIFIED'"
                " ORDER BY e.id DESC LIMIT 1",
                (channel_key, video_id)).fetchone()
            if row is not None:
                return _parse_iso(row["at"])
        return None

    # -- snapshots -------------------------------------------------------------
    def save_snapshot(self, job: dict[str, Any], offset_days: int,
                      scheduled_for: datetime, stats: dict[str, Any],
                      collected_at: datetime) -> dict[str, Any]:
        cur = self.conn.execute(
            "INSERT OR REPLACE INTO video_feedback (job_id, channel_key,"
            " video_id, offset_days, scheduled_for, collected_at,"
            " view_count, like_count, comment_count)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job["job_id"], job["channel_key"], job["video_id"],
             offset_days, _iso(scheduled_for), _iso(collected_at),
             stats.get("view_count"), stats.get("like_count"),
             stats.get("comment_count")))
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM video_feedback WHERE id = ?",
            (cur.lastrowid,)).fetchone()
        return dict(row)

    def collected_offsets(self, job_id: int) -> set[int]:
        return {r["offset_days"] for r in self.conn.execute(
            "SELECT offset_days FROM video_feedback WHERE job_id = ?",
            (job_id,))}

    def list_snapshots(self, channel_key: str,
                       video_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM video_feedback WHERE channel_key = ?"
            " AND video_id = ? ORDER BY offset_days", (channel_key, video_id))]

    def counts(self, channel_key: str) -> dict[str, int]:
        videos = self.conn.execute(
            "SELECT COUNT(DISTINCT video_id) AS n FROM video_feedback"
            " WHERE channel_key = ?", (channel_key,)).fetchone()["n"]
        snaps = self.conn.execute(
            "SELECT COUNT(*) AS n FROM video_feedback WHERE channel_key = ?",
            (channel_key,)).fetchone()["n"]
        return {"videos_with_feedback": videos, "snapshots": snaps}


# ---------------------------------------------------------------------------
# Collector — due computation + collection
# ---------------------------------------------------------------------------

class FeedbackCollector:
    def __init__(self, cfg: dict[str, Any], registry: VideoRegistry,
                 store: FeedbackStore) -> None:
        self.cfg = cfg
        self.channel_key = cfg["channel_key"]
        self.registry = registry
        self.store = store

    def verified_jobs(self) -> list[dict[str, Any]]:
        """VERIFIED jobs with their Step 6 apply time attached."""
        out = []
        rows = self.registry.conn.execute(
            "SELECT * FROM jobs WHERE channel_key = ? AND state = 'VERIFIED'"
            " ORDER BY job_id", (self.channel_key,))
        for row in rows:
            job = dict(row)
            applied = self.store.apply_time(self.channel_key,
                                            job["video_id"])
            if applied is None:
                continue  # verified without a Step 6 apply record: no anchor
            job["applied_at"] = _iso(applied)
            out.append(job)
        return out

    def due(self, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        """Snapshots whose scheduled time has arrived and that have
        not been collected yet. Pure DB computation — no API calls."""
        now = now or _utcnow()
        items: list[dict[str, Any]] = []
        for job in self.verified_jobs():
            applied = _parse_iso(job["applied_at"])
            assert applied is not None  # set by verified_jobs()
            collected = self.store.collected_offsets(job["job_id"])
            for offset in FEEDBACK_OFFSETS_DAYS:
                if offset in collected:
                    continue
                scheduled = applied + timedelta(days=offset)
                if scheduled <= now:
                    items.append({
                        "job_id": job["job_id"],
                        "channel_key": self.channel_key,
                        "video_id": job["video_id"],
                        "offset_days": offset,
                        "applied_at": job["applied_at"],
                        "scheduled_for": _iso(scheduled),
                    })
        items.sort(key=lambda d: (d["scheduled_for"], d["video_id"]))
        return items

    def collect_due(self, service: StatsService,
                    now: Optional[datetime] = None) -> dict[str, Any]:
        """Collect every due snapshot. Data collection only — this
        NEVER writes to YouTube and never changes any video or job."""
        now = now or _utcnow()
        collected: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for item in self.due(now):
            stats = service.get_video_stats(item["video_id"])
            if stats is None:
                skipped.append({**item, "reason": "video not found"})
                continue
            job = self.registry.get_job(self.channel_key, item["video_id"])
            row = self.store.save_snapshot(
                job, item["offset_days"],
                _parse_iso(item["scheduled_for"]), stats, now)
            collected.append(row)
        return {"collected": collected, "skipped": skipped,
                "checked_at": _iso(now)}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="feedback",
        description="Step 7 — Performance Feedback snapshots "
                    "(DESIGN-CHATGPT-v2.md §6 Step 7; collection only)")
    parser.add_argument("--channel", default="gagan_fan_club",
                        help="channel key (config file name in config/channels/)")
    parser.add_argument("--db", default=None,
                        help="override SQLite database path")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--feedback-due", action="store_true",
                      help="list snapshots due for collection (DB only)")
    mode.add_argument("--collect", action="store_true",
                      help="collect all due snapshots via the API")
    mode.add_argument("--show", metavar="VIDEO_ID",
                      help="show the feedback timeline for one video")
    args = parser.parse_args(argv)

    cm = ChannelManager()
    try:
        cfg = cm.load(args.channel)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    db_path = args.db or cfg["_paths"]["database_file"]
    registry = VideoRegistry(db_path)
    store = FeedbackStore(db_path)
    try:
        collector = FeedbackCollector(cfg, registry, store)
        if args.show:
            rows = store.list_snapshots(cfg["channel_key"], args.show)
            applied = store.apply_time(cfg["channel_key"], args.show)
            print(f"Video: {args.show}  applied_at: "
                  f"{_iso(applied) if applied else '(no Step 6 apply)'}")
            if not rows:
                print("Feedback: (no snapshots collected yet)")
            for row in rows:
                print(f"  +{row['offset_days']:>2}d  scheduled="
                      f"{row['scheduled_for']}  collected="
                      f"{row['collected_at']}  views={row['view_count']} "
                      f"likes={row['like_count']} "
                      f"comments={row['comment_count']}")
            return 0
        if args.feedback_due:
            due = collector.due()
            print(json.dumps({"due_count": len(due), "due": due},
                             indent=2, ensure_ascii=False))
            return 0
        # --collect
        try:
            creds = build_credentials(cfg)
        except (AuthRequiredError, AuthSetupError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        summary = collector.collect_due(RequestsStatsClient(creds))
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0
    except Step7FeedbackError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
        registry.close()


if __name__ == "__main__":
    raise SystemExit(main())
