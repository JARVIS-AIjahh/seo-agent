"""Status Report — one view of a channel's SEO Agent state.

Part of BUILD STEP 7 (see DESIGN-CHATGPT-v2.md §6 Step 7).

Read-only reporting over the stores the earlier steps maintain:
baseline size, jobs by state, packs waiting on Boss's Mode 1
approval, the OAuth token's scopes, Step 7 feedback progress — plus
the standing Testing-mode warning below, which stays visible until
the OAuth app is published (README-STEP7.md has the exact steps).

CLI:
  python -m agents.status [--channel KEY] [--all] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

try:  # package import (python -m agents.status)
    from .channel_manager import ChannelManager, ConfigError
    from .feedback import FeedbackCollector, FeedbackStore
    from .generator import GeneratorStore
    from .publisher import PublisherStore
    from .upload_watcher import VideoRegistry
except ImportError:  # direct script execution
    from channel_manager import ChannelManager, ConfigError  # type: ignore
    from feedback import FeedbackCollector, FeedbackStore  # type: ignore
    from generator import GeneratorStore  # type: ignore
    from publisher import PublisherStore  # type: ignore
    from upload_watcher import VideoRegistry  # type: ignore


#: OAuth publishing status: the app WAS in "Testing" mode (refresh
#: tokens would have expired ~7 days after grant), but on 2026-12-01
#: the owner approved publishing: public homepage + privacy-policy
#: pages were created, the app was pushed to "In production" in the
#: Cloud Console, and a fresh production refresh token was minted via
#: the --reauth consent flow. The 7-day expiry no longer applies.
TESTING_MODE_WARNING = (
    "OAuth app is In production (published 2026-12-01); the current "
    "refresh token was granted after publishing and does not carry "
    "the 7-day Testing-mode expiry.")


def _token_scopes(cfg: dict[str, Any]) -> dict[str, Any]:
    """Token presence + scope NAMES only. The token value itself is
    never read into the report."""
    path = Path(cfg["_paths"]["token_file"])
    info: dict[str, Any] = {"token_file": cfg["oauth"]["token_file"],
                            "token_present": path.is_file(),
                            "config_scopes": list(cfg["oauth"]["scopes"]),
                            "token_scopes": None}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data.get("scopes"), list):
                info["token_scopes"] = data["scopes"]
        except (ValueError, OSError):
            pass  # presence is reported; contents stay private
    return info


def build_status(cm: ChannelManager, channel_key: str,
                 db_override: Optional[str] = None) -> dict[str, Any]:
    cfg = cm.load(channel_key)
    db_path = db_override or cfg["_paths"]["database_file"]
    registry = VideoRegistry(db_path)
    gen_store = GeneratorStore(db_path)
    pub_store = PublisherStore(db_path)
    fb_store = FeedbackStore(db_path)
    try:
        key = cfg["channel_key"]
        counts = registry.counts(key)
        channel_row = registry.conn.execute(
            "SELECT * FROM channel_state WHERE channel_key = ?",
            (key,)).fetchone()
        by_state = {r["state"]: r["n"] for r in registry.conn.execute(
            "SELECT state, COUNT(*) AS n FROM jobs WHERE channel_key = ?"
            " GROUP BY state ORDER BY state", (key,))}

        pending = []
        for row in registry.conn.execute(
                "SELECT * FROM jobs WHERE channel_key = ?"
                " AND state = 'APPROVAL_PENDING' ORDER BY job_id", (key,)):
            job = dict(row)
            pack = gen_store.get_pack(key, job["video_id"])
            approval = pub_store.get_approval(pack) if pack else None
            pending.append({
                "video_id": job["video_id"],
                "job_id": job["job_id"],
                "pack_id": pack["id"] if pack else None,
                "approval": ("recorded" if approval else
                             "awaiting Boss (Mode 1)"),
            })

        collector = FeedbackCollector(cfg, registry, fb_store)
        due = collector.due()
        fb_counts = fb_store.counts(key)

        return {
            "channel_key": key,
            "channel_name": cfg["channel_name"],
            "channel_id": cfg["channel_id"],
            "owner_account": cfg["owner_account"],
            "niche": cfg["niche"],
            "automation": cfg["automation"],
            "baseline": {
                "known_videos": counts["known_videos"],
                "baseline_done": bool(channel_row["baseline_done"])
                if channel_row else False,
                "baseline_at": channel_row["baseline_at"]
                if channel_row else None,
                "last_poll_at": channel_row["last_poll_at"]
                if channel_row else None,
            },
            "jobs": {"total": counts["jobs"], "by_state": by_state},
            "approvals_pending": pending,
            "token": _token_scopes(cfg),
            "oauth_warning": TESTING_MODE_WARNING,
            "feedback": {
                "videos_with_feedback": fb_counts["videos_with_feedback"],
                "snapshots_collected": fb_counts["snapshots"],
                "due_now": len(due),
                "next_due": due[0] if due else None,
            },
        }
    finally:
        fb_store.close()
        pub_store.close()
        gen_store.close()
        registry.close()


def render_text(status: dict[str, Any]) -> str:
    lines = [
        f"Channel: {status['channel_name']} ({status['channel_key']})",
        f"  channel_id: {status['channel_id']}",
        f"  owner: {status['owner_account']}   niche: {status['niche']}",
        f"Baseline: {status['baseline']['known_videos']} known videos, "
        f"baseline_done={status['baseline']['baseline_done']} "
        f"at {status['baseline']['baseline_at']}, "
        f"last poll {status['baseline']['last_poll_at']}",
        f"Jobs: {status['jobs']['total']} total — "
        + (", ".join(f"{state}={n}" for state, n in
                     status["jobs"]["by_state"].items()) or "none"),
        f"Approvals pending (Mode 1): {len(status['approvals_pending'])}",
    ]
    for item in status["approvals_pending"]:
        lines.append(f"  - {item['video_id']}  pack #{item['pack_id']}  "
                     f"approval: {item['approval']}")
    token = status["token"]
    lines.append(f"Token: present={token['token_present']}  "
                 f"file={token['token_file']}")
    lines.append(f"  scopes: {', '.join(token['config_scopes'])}")
    fb = status["feedback"]
    lines.append(f"Feedback: {fb['snapshots_collected']} snapshots over "
                 f"{fb['videos_with_feedback']} videos; "
                 f"{fb['due_now']} due now")
    lines.append("")
    lines.append(status["oauth_warning"])
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="status",
        description="Step 7 — SEO Agent status report (read-only)")
    parser.add_argument("--channel", default="gagan_fan_club",
                        help="channel key (config file name in config/channels/)")
    parser.add_argument("--all", action="store_true",
                        help="report every configured channel")
    parser.add_argument("--db", default=None,
                        help="override SQLite database path")
    parser.add_argument("--json", action="store_true",
                        help="print the raw status dict as JSON")
    args = parser.parse_args(argv)

    cm = ChannelManager()
    keys = cm.list_channels() if args.all else [args.channel]
    try:
        reports = [build_status(cm, key, db_override=args.db)
                   for key in keys]
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(reports, indent=2, ensure_ascii=False))
    else:
        print("\n\n".join(render_text(r) for r in reports))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
