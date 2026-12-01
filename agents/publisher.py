"""Publisher — Automatic Application (BUILD STEP 6).

Implements DESIGN-CHATGPT-v2.md §1.8 / §1.9 / §1.10 / §4 Mode 1 /
§6 Step 6, under the §5 safety rules:

  * **Approval gate (§4 Mode 1, supervised).** A pack is applied only
    when (a) the Step 5 Quality Auditor's latest verdict for it is
    PASS and (b) an explicit human approval for *this exact pack*
    (bound to a fingerprint of its title/description/tags) is recorded
    in the DB via ``--approve``. ``--apply`` refuses otherwise.
  * **Validate before every write (§5 rule 2).** The token's channel
    ID must equal the config ``channel_id``; the target video must be
    the job's video, must exist, and must belong to that channel.
    Any mismatch aborts before anything is written.
  * **Never change visibility (§5 rule 3).** The publisher never
    writes ``status.privacyStatus`` from anything but the value just
    read back from the API: the full existing ``snippet`` + ``status``
    are re-sent with only title/description/tags replaced, because
    ``videos.update`` overwrites omitted fields (§1.9).
  * **Rollback snapshot (§1.9).** The complete pre-write video
    resource is persisted BEFORE the update call; ``--rollback``
    restores it with one update call and verifies the restore.
  * **Post-publish verification (§1.10).** After applying, the video
    is re-fetched and title/description/tags (and the untouched
    privacy status) must match exactly. Success walks the job
    APPROVAL_PENDING -> APPLYING -> VERIFIED; any failure after the
    APPLYING transition lands the job in FAILED with the reason.

Scope note: ``videos.update`` needs the ``youtube.force-ssl`` scope.
The Step 1 token was granted ``youtube.readonly`` only, so the
channel config now requests both scopes and the owner re-consents
once via ``upload_watcher --auth --reauth`` (see README-STEP6.md).

CLI:
  python -m agents.publisher --approve VIDEO_ID [--channel KEY] [--note TEXT]
  python -m agents.publisher --apply VIDEO_ID   [--channel KEY]
  python -m agents.publisher --rollback VIDEO_ID [--channel KEY]
  python -m agents.publisher --show VIDEO_ID    [--channel KEY]
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Protocol

try:  # package import (python -m agents.publisher)
    from .channel_manager import ChannelManager, ConfigError
    from .generator import GeneratorStore
    from .upload_watcher import (
        AuthRequiredError,
        AuthSetupError,
        ChannelMismatchError,
        RequestsYouTubeClient,
        StateTransitionError,
        VideoRegistry,
        build_credentials,
    )
except ImportError:  # direct script execution
    from channel_manager import ChannelManager, ConfigError  # type: ignore
    from generator import GeneratorStore  # type: ignore
    from upload_watcher import (  # type: ignore
        AuthRequiredError,
        AuthSetupError,
        ChannelMismatchError,
        RequestsYouTubeClient,
        StateTransitionError,
        VideoRegistry,
        build_credentials,
    )


class Step6Error(RuntimeError):
    """A Step 6 action cannot proceed (gate, validation, bad state)."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pack_fingerprint(pack: dict[str, Any]) -> str:
    """Stable fingerprint of a pack's content. An approval is bound
    to this, so regenerating a pack (even under the same pack row)
    invalidates earlier approvals — approval is for exact content."""
    blob = json.dumps(
        {"title": pack["title"], "description": pack["description"],
         "tags": list(pack["tags"])},
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Write-capable API client (requests-based, like Steps 1-5)
# ---------------------------------------------------------------------------

class PublishService(Protocol):
    """Minimal surface the publisher needs (easy to fake in tests)."""

    def get_my_channel(self) -> dict[str, Any]:
        """{'channel_id': str, 'uploads_playlist_id': str}."""
        ...

    def get_video_resource(self, video_id: str) -> Optional[dict[str, Any]]:
        """The raw videos.list item ({id, snippet, status}) or None."""
        ...

    def update_video_resource(self, resource: dict[str, Any]) -> dict[str, Any]:
        """PUT the full resource via videos.update; returns the stored one."""
        ...


class RequestsPublishClient(RequestsYouTubeClient):
    """Adds raw-resource reads + the videos.update write to the
    Step 1 requests client (same proxy-safe transport, same token)."""

    def _request(self, method: str, path: str, params: dict[str, Any],
                 json_body: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        if not self._creds.valid:
            from google.auth.transport.requests import Request  # type: ignore

            self._creds.refresh(Request())
        resp = self._session.request(
            method,
            f"{self.API_BASE}/{path}",
            params={k: v for k, v in params.items() if v is not None},
            json=json_body,
            headers={"Authorization": f"Bearer {self._creds.token}"},
            timeout=30,
        )
        if resp.status_code != 200:
            detail = ""
            try:
                detail = (resp.json().get("error", {}).get("message")
                          or resp.reason or "")
            except ValueError:
                detail = resp.reason or ""
            raise RuntimeError(
                f"YouTube API {path} failed: HTTP {resp.status_code} "
                f"{detail}".strip())
        return resp.json()

    def get_video_resource(self, video_id: str) -> Optional[dict[str, Any]]:
        resp = self._get("videos", {"part": "snippet,status", "id": video_id})
        items = resp.get("items") or []
        return items[0] if items else None

    def update_video_resource(self, resource: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "videos",
                             {"part": "snippet,status"}, json_body=resource)


# ---------------------------------------------------------------------------
# Persistence — Step 6 tables in the same SQLite DB (Steps 1-5 intact)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pack_approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pack_id INTEGER NOT NULL,
    job_id INTEGER NOT NULL,
    channel_key TEXT NOT NULL,
    video_id TEXT NOT NULL,
    pack_fingerprint TEXT NOT NULL,
    approved_by TEXT NOT NULL DEFAULT 'boss',
    note TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (pack_id, pack_fingerprint)
);
CREATE TABLE IF NOT EXISTS publish_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    pack_id INTEGER,
    channel_key TEXT NOT NULL,
    video_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'pre_apply',
    resource TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS publish_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    pack_id INTEGER,
    channel_key TEXT NOT NULL,
    video_id TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);
"""


class PublisherStore:
    """SQLite persistence for approvals, snapshots and publish runs."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- approvals ---------------------------------------------------------
    def record_approval(self, pack: dict[str, Any],
                        note: Optional[str] = None) -> dict[str, Any]:
        """Record Boss's Mode 1 approval for one exact pack (idempotent
        per pack content: re-approving the same content is a no-op)."""
        fingerprint = pack_fingerprint(pack)
        self.conn.execute(
            "INSERT OR IGNORE INTO pack_approvals (pack_id, job_id,"
            " channel_key, video_id, pack_fingerprint, approved_by,"
            " note, created_at) VALUES (?, ?, ?, ?, ?, 'boss', ?, ?)",
            (pack["id"], pack["job_id"], pack["channel_key"],
             pack["video_id"], fingerprint, note, _utcnow()))
        self.conn.commit()
        return self.get_approval(pack)

    def get_approval(self, pack: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The approval for THIS pack content, or None. An approval
        recorded for different content (stale pack) does not match."""
        row = self.conn.execute(
            "SELECT * FROM pack_approvals WHERE pack_id = ?"
            " AND pack_fingerprint = ?",
            (pack["id"], pack_fingerprint(pack))).fetchone()
        return dict(row) if row else None

    # -- snapshots ---------------------------------------------------------
    def save_snapshot(self, job: dict[str, Any],
                      pack_id: Optional[int], resource: dict[str, Any],
                      kind: str = "pre_apply") -> dict[str, Any]:
        cur = self.conn.execute(
            "INSERT INTO publish_snapshots (job_id, pack_id, channel_key,"
            " video_id, kind, resource, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (job["job_id"], pack_id, job["channel_key"], job["video_id"],
             kind, json.dumps(resource, ensure_ascii=False), _utcnow()))
        self.conn.commit()
        return self.get_snapshot(cur.lastrowid)

    def get_snapshot(self, snapshot_id: int) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM publish_snapshots WHERE id = ?",
            (snapshot_id,)).fetchone()
        out = dict(row)
        out["resource"] = json.loads(out["resource"])
        return out

    def latest_snapshot(self, channel_key: str, video_id: str,
                        kind: str = "pre_apply") -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM publish_snapshots WHERE channel_key = ?"
            " AND video_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
            (channel_key, video_id, kind)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["resource"] = json.loads(out["resource"])
        return out

    def list_snapshots(self, channel_key: str,
                       video_id: str) -> list[dict[str, Any]]:
        out = []
        for row in self.conn.execute(
                "SELECT * FROM publish_snapshots WHERE channel_key = ?"
                " AND video_id = ? ORDER BY id", (channel_key, video_id)):
            rec = dict(row)
            rec["resource"] = json.loads(rec["resource"])
            out.append(rec)
        return out

    # -- runs ---------------------------------------------------------------
    def save_run(self, job: dict[str, Any], pack_id: Optional[int],
                 action: str, status: str,
                 detail: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        cur = self.conn.execute(
            "INSERT INTO publish_runs (job_id, pack_id, channel_key,"
            " video_id, action, status, detail, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (job["job_id"], pack_id, job["channel_key"], job["video_id"],
             action, status,
             json.dumps(detail, ensure_ascii=False) if detail else None,
             _utcnow()))
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM publish_runs WHERE id = ?",
                                (cur.lastrowid,)).fetchone()
        out = dict(row)
        out["detail"] = json.loads(out["detail"]) if out["detail"] else None
        return out

    def list_runs(self, channel_key: str,
                  video_id: str) -> list[dict[str, Any]]:
        out = []
        for row in self.conn.execute(
                "SELECT * FROM publish_runs WHERE channel_key = ?"
                " AND video_id = ? ORDER BY id", (channel_key, video_id)):
            rec = dict(row)
            rec["detail"] = json.loads(rec["detail"]) if rec["detail"] else None
            out.append(rec)
        return out


# ---------------------------------------------------------------------------
# Verification (§1.10)
# ---------------------------------------------------------------------------

def verify_applied(resource: Optional[dict[str, Any]], pack: dict[str, Any],
                   snapshot_resource: dict[str, Any]) -> list[str]:
    """Diff a re-fetched video resource against the pack (+ the
    snapshot's privacy status). Empty list = exact match. Tags are
    compared order-insensitively: the real API returns them sorted
    alphabetically regardless of the order sent (proven live on
    0WY_K69fMao), so tag order carries no meaning."""
    if resource is None:
        return ["video not found on re-fetch after update"]
    snippet = resource.get("snippet") or {}
    diffs: list[str] = []
    if snippet.get("title") != pack["title"]:
        diffs.append(
            f"title mismatch: applied {snippet.get('title')!r} "
            f"!= pack {pack['title']!r}")
    if (snippet.get("description") or "") != pack["description"]:
        diffs.append("description mismatch after update")
    applied_tags = list(snippet.get("tags") or [])
    if sorted(applied_tags) != sorted(pack["tags"]):
        diffs.append(
            f"tags mismatch: applied {applied_tags!r} "
            f"!= pack {list(pack['tags'])!r}")
    before = (snapshot_resource.get("status") or {}).get("privacyStatus")
    after = (resource.get("status") or {}).get("privacyStatus")
    if after != before:
        diffs.append(
            f"privacyStatus changed: {before!r} -> {after!r} "
            "(publisher must never change visibility)")
    return diffs


def _verify_with_retry(service: "PublishService", video_id: str,
                       verify) -> list[str]:
    """Re-read + verify, retrying through YouTube's read-after-write
    lag: a videos.list issued right after a successful update can
    return the pre-update state for a minute or more (proven live
    2026-12-01 on pNjPiDOA50k — the update had succeeded while the
    first verification read still showed the old title and tags,
    and a fresh read ~3 minutes later matched the pack exactly).
    Only a mismatch that survives every retry is a real failure."""
    diffs = verify(service.get_video_resource(video_id))
    for delay in (30, 60, 120):
        if not diffs:
            return diffs
        time.sleep(delay)
        diffs = verify(service.get_video_resource(video_id))
    return diffs


def verify_restored(resource: Optional[dict[str, Any]],
                    snapshot_resource: dict[str, Any]) -> list[str]:
    """Diff a re-fetched resource against a rollback snapshot."""
    if resource is None:
        return ["video not found on re-fetch after rollback"]
    diffs: list[str] = []
    for part in ("snippet", "status"):
        if (resource.get(part) or {}) != (snapshot_resource.get(part) or {}):
            diffs.append(f"{part} differs from the rollback snapshot")
    return diffs


# ---------------------------------------------------------------------------
# Pipeline — APPROVAL_PENDING -> APPLYING -> VERIFIED (or FAILED)
# ---------------------------------------------------------------------------

class Step6Pipeline:
    def __init__(self, cfg: dict[str, Any], registry: VideoRegistry,
                 gen_store: GeneratorStore, pub_store: PublisherStore,
                 service: Optional[PublishService] = None) -> None:
        self.cfg = cfg
        self.channel_key = cfg["channel_key"]
        self.registry = registry
        self.gen_store = gen_store
        self.pub_store = pub_store
        self.service = service

    # -- shared guards ------------------------------------------------------
    def _job(self, video_id: str) -> dict[str, Any]:
        job = self.registry.get_job(self.channel_key, video_id)
        if job is None:
            raise Step6Error(
                f"no job for video {video_id} on channel "
                f"{self.channel_key} — run Steps 1-5 first")
        return job

    def _passed_pack(self, video_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """(pack, latest audit) — Step 6 only ever touches a pack
        whose latest audit verdict is PASS."""
        pack = self.gen_store.get_pack(self.channel_key, video_id)
        if pack is None:
            raise Step6Error(
                f"no SEO pack stored for {video_id} — run Step 5 first")
        audit = self.gen_store.latest_audit(self.channel_key, video_id)
        if audit is None or audit["verdict"] != "pass":
            raise Step6Error(
                f"pack for {video_id} has no PASSING audit — Step 6 "
                "never applies an unaudited or failed pack")
        return pack, audit

    def _require_service(self) -> PublishService:
        if self.service is None:
            raise Step6Error("no YouTube service configured for this run")
        return self.service

    def _validate_channel(self, service: PublishService) -> str:
        """Safety Rule 2: the token must belong to the config channel."""
        info = service.get_my_channel()
        channel_id = info["channel_id"]
        if (ChannelManager.channel_id_confirmed(self.cfg)
                and channel_id != self.cfg["channel_id"]):
            raise ChannelMismatchError(
                f"token belongs to channel {channel_id}, config expects "
                f"{self.cfg['channel_id']} — aborting before any write")
        return channel_id

    # -- approve (Mode 1 gate; DB only, no API calls) ------------------------
    def approve(self, video_id: str,
                note: Optional[str] = None) -> dict[str, Any]:
        job = self._job(video_id)
        if job["state"] != "APPROVAL_PENDING":
            raise Step6Error(
                f"job for {video_id} is in state {job['state']} — "
                "approval is recorded only while a job waits in "
                "APPROVAL_PENDING")
        pack, _audit = self._passed_pack(video_id)
        approval = self.pub_store.record_approval(pack, note=note)
        return {"video_id": video_id, "job_state": job["state"],
                "pack_id": pack["id"], "approval_id": approval["id"],
                "approved_by": approval["approved_by"],
                "approved_at": approval["created_at"]}

    # -- apply ----------------------------------------------------------------
    def apply(self, video_id: str) -> dict[str, Any]:
        job = self._job(video_id)
        if job["state"] != "APPROVAL_PENDING":
            raise Step6Error(
                f"job for {video_id} is in state {job['state']} — Step 6 "
                "applies only from APPROVAL_PENDING")
        pack, _audit = self._passed_pack(video_id)
        if self.pub_store.get_approval(pack) is None:
            raise Step6Error(
                f"pack #{pack['id']} for {video_id} has no recorded "
                "approval — Mode 1 (supervised) requires Boss's "
                "approval first: publisher --approve " + video_id)
        service = self._require_service()

        # --- validate BEFORE any state change or write (Safety Rule 2)
        channel_id = self._validate_channel(service)
        resource = service.get_video_resource(video_id)
        if resource is None:
            raise Step6Error(
                f"video {video_id} not found via the API — aborting")
        if resource.get("id") != video_id:
            raise Step6Error(
                f"API returned video {resource.get('id')!r} for target "
                f"{video_id!r} — aborting before any write")
        owner = (resource.get("snippet") or {}).get("channelId")
        if owner and owner != self.cfg["channel_id"]:
            raise ChannelMismatchError(
                f"video {video_id} belongs to channel {owner}, not "
                f"{self.cfg['channel_id']} — aborting before any write")

        job = self.registry.transition_job(
            self.channel_key, video_id, "APPLYING",
            note="step6: applying approved pack "
                 f"#{pack['id']} (Mode 1)")

        # --- rollback snapshot BEFORE the write (§1.9) — then apply
        snapshot = self.pub_store.save_snapshot(
            job, pack["id"], resource, kind="pre_apply")
        updated = copy.deepcopy(resource)
        snippet = dict(updated.get("snippet") or {})
        snippet["title"] = pack["title"]
        snippet["description"] = pack["description"]
        snippet["tags"] = list(pack["tags"])
        updated["snippet"] = snippet
        # status is re-sent exactly as read — privacyStatus untouched.
        updated["status"] = copy.deepcopy(resource.get("status") or {})

        try:
            service.update_video_resource(updated)
            diffs = _verify_with_retry(
                service, video_id,
                lambda fresh: verify_applied(fresh, pack, resource))
        except Exception as exc:  # API failure mid-apply
            self.pub_store.save_run(
                job, pack["id"], "apply", "failed",
                {"error": f"{type(exc).__name__}: {exc}",
                 "snapshot_id": snapshot["id"]})
            self.registry.transition_job(
                self.channel_key, video_id, "FAILED",
                note="step6: apply failed — rollback snapshot "
                     f"#{snapshot['id']} kept",
                error=f"apply failed: {exc}")
            raise Step6Error(
                f"apply failed for {video_id}: {exc} (job FAILED; "
                f"rollback snapshot #{snapshot['id']} is stored)") from exc

        if diffs:
            self.pub_store.save_run(
                job, pack["id"], "apply", "failed",
                {"diffs": diffs, "snapshot_id": snapshot["id"]})
            self.registry.transition_job(
                self.channel_key, video_id, "FAILED",
                note="step6: post-apply verification mismatch",
                error="verification mismatch: " + "; ".join(diffs))
            return {"video_id": video_id, "job_state": "FAILED",
                    "pack_id": pack["id"], "snapshot_id": snapshot["id"],
                    "channel_id": channel_id, "verified": False,
                    "diffs": diffs}

        self.pub_store.save_run(
            job, pack["id"], "apply", "verified",
            {"snapshot_id": snapshot["id"]})
        job = self.registry.transition_job(
            self.channel_key, video_id, "VERIFIED",
            note="step6: applied + verified via Data API "
                 "(visibility untouched)")
        return {"video_id": video_id, "job_state": job["state"],
                "pack_id": pack["id"], "snapshot_id": snapshot["id"],
                "channel_id": channel_id, "verified": True, "diffs": []}

    # -- rollback ---------------------------------------------------------------
    def rollback(self, video_id: str) -> dict[str, Any]:
        job = self._job(video_id)
        snapshot = self.pub_store.latest_snapshot(
            self.channel_key, video_id, kind="pre_apply")
        if snapshot is None:
            raise Step6Error(
                f"no pre-apply snapshot stored for {video_id} — "
                "nothing to roll back")
        if job["state"] not in ("APPLYING", "VERIFIED", "FAILED"):
            raise Step6Error(
                f"job for {video_id} is in state {job['state']} — "
                "rollback applies to a job Step 6 has touched "
                "(APPLYING / VERIFIED / FAILED)")
        service = self._require_service()
        self._validate_channel(service)
        target = snapshot["resource"]
        if target.get("id") != video_id:
            raise Step6Error(
                f"snapshot #{snapshot['id']} is for video "
                f"{target.get('id')!r}, not {video_id!r} — refusing")

        current = service.get_video_resource(video_id)
        if current is None:
            raise Step6Error(
                f"video {video_id} not found via the API — aborting")
        # Snapshot the current state too, so a rollback is itself
        # reversible/auditable.
        self.pub_store.save_snapshot(
            job, snapshot["pack_id"], current, kind="pre_rollback")
        restore = {"id": target["id"],
                   "snippet": copy.deepcopy(target.get("snippet") or {}),
                   "status": copy.deepcopy(target.get("status") or {})}
        try:
            service.update_video_resource(restore)
            diffs = _verify_with_retry(
                service, video_id,
                lambda fresh: verify_restored(fresh, target))
        except Exception as exc:
            self.pub_store.save_run(
                job, snapshot["pack_id"], "rollback", "failed",
                {"error": f"{type(exc).__name__}: {exc}",
                 "snapshot_id": snapshot["id"]})
            raise Step6Error(
                f"rollback failed for {video_id}: {exc}") from exc
        if diffs:
            self.pub_store.save_run(
                job, snapshot["pack_id"], "rollback", "failed",
                {"diffs": diffs, "snapshot_id": snapshot["id"]})
            return {"video_id": video_id, "job_state": job["state"],
                    "snapshot_id": snapshot["id"], "verified": False,
                    "diffs": diffs}
        self.pub_store.save_run(
            job, snapshot["pack_id"], "rollback", "verified",
            {"snapshot_id": snapshot["id"]})
        return {"video_id": video_id, "job_state": job["state"],
                "snapshot_id": snapshot["id"], "verified": True,
                "diffs": []}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_service(cfg: dict[str, Any]) -> RequestsPublishClient:
    creds = build_credentials(cfg)
    return RequestsPublishClient(creds)


def _print_show(cfg: dict[str, Any], registry: VideoRegistry,
                gen_store: GeneratorStore, pub_store: PublisherStore,
                video_id: str) -> None:
    job = registry.get_job(cfg["channel_key"], video_id)
    print(f"Video: {video_id}  job state: "
          f"{job['state'] if job else '(no job)'}")
    pack = gen_store.get_pack(cfg["channel_key"], video_id)
    if pack is None:
        print("Pack: (none)")
        return
    audit = gen_store.latest_audit(cfg["channel_key"], video_id)
    approval = pub_store.get_approval(pack)
    print(f"Pack #{pack['id']}  status={pack['status']}  "
          f"audit={audit['verdict'] if audit else '(none)'}  "
          f"approval={'#' + str(approval['id']) if approval else '(none)'}")
    for snap in pub_store.list_snapshots(cfg["channel_key"], video_id):
        print(f"Snapshot #{snap['id']}  kind={snap['kind']}  "
              f"at={snap['created_at']}")
    for run in pub_store.list_runs(cfg["channel_key"], video_id):
        print(f"Run #{run['id']}  {run['action']} -> {run['status']}  "
              f"at={run['created_at']}  detail={run['detail']}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="publisher",
        description="Step 6 — Publisher (DESIGN-CHATGPT-v2.md "
                    "§1.8/§1.9/§1.10, Mode 1 supervised)")
    parser.add_argument("--channel", default="gagan_fan_club",
                        help="channel key (config file name in config/channels/)")
    parser.add_argument("--db", default=None,
                        help="override SQLite database path")
    parser.add_argument("--note", default=None,
                        help="with --approve: free-text approval note")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--approve", metavar="VIDEO_ID",
                      help="record Boss's Mode 1 approval for the "
                           "video's audit-passed pack (DB only)")
    mode.add_argument("--apply", metavar="VIDEO_ID",
                      help="apply the approved pack via videos.update, "
                           "with snapshot + post-apply verification")
    mode.add_argument("--rollback", metavar="VIDEO_ID",
                      help="restore the pre-apply snapshot and verify")
    mode.add_argument("--show", metavar="VIDEO_ID",
                      help="show pack/approval/snapshot/run state")
    args = parser.parse_args(argv)

    cm = ChannelManager()
    try:
        cfg = cm.load(args.channel)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    db_path = args.db or cfg["_paths"]["database_file"]
    registry = VideoRegistry(db_path)
    gen_store = GeneratorStore(db_path)
    pub_store = PublisherStore(db_path)
    try:
        if args.show:
            _print_show(cfg, registry, gen_store, pub_store, args.show)
            return 0
        if args.approve:
            pipeline = Step6Pipeline(cfg, registry, gen_store, pub_store)
            summary = pipeline.approve(args.approve, note=args.note)
            print(f"Approval #{summary['approval_id']} recorded for "
                  f"{summary['video_id']} (pack #{summary['pack_id']}) "
                  f"by {summary['approved_by']} at "
                  f"{summary['approved_at']} — job state: "
                  f"{summary['job_state']}")
            return 0

        video_id = args.apply or args.rollback
        try:
            service = _build_service(cfg)
        except (AuthRequiredError, AuthSetupError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        pipeline = Step6Pipeline(cfg, registry, gen_store, pub_store,
                                 service=service)
        summary = (pipeline.apply(args.apply) if args.apply
                   else pipeline.rollback(args.rollback))
        print(f"Video: {summary['video_id']}  job state: "
              f"{summary['job_state']}  verified: {summary['verified']}")
        if summary["diffs"]:
            print("Diffs:")
            for diff in summary["diffs"]:
                print(f"  - {diff}")
        return 0 if summary["verified"] else 1
    except (Step6Error, StateTransitionError, ChannelMismatchError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        pub_store.close()
        gen_store.close()
        registry.close()


if __name__ == "__main__":
    raise SystemExit(main())
