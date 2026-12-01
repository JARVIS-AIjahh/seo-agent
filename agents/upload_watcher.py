"""Upload Watcher — detects new uploads and creates exactly one job each.

Part of BUILD STEP 1 (see DESIGN-CHATGPT-v2.md §1.2, §1.3, §5).

Behaviour:
  * Polls the channel's **uploads playlist** via the YouTube Data API
    (authenticated; sees Public AND Unlisted uploads, unlike RSS).
  * First ever run for a channel = **baseline**: every existing video is
    registered as known and NO jobs are created (Safety Rule 4).
  * Later polls: each genuinely new video gets a persistent SQLite job in
    state DETECTED (Safety Rule 1 — never lose an upload). Dedupe is on
    video_id, so re-polls never create a second job.
  * Privacy filter from config: private videos are skipped unless
    ``automation.process_private`` is true; unlisted are processed when
    ``automation.process_unlisted`` is true. This watcher NEVER changes a
    video's visibility (Safety Rule 3).

OAuth:
  Real credentials require the channel owner's own Google sign-in, but the
  flow is a **manual copy-paste** one (this VM is headless — no local
  browser / redirect listener):

      python -m agents.upload_watcher --auth --channel gagan_fan_club

  prints an authorization URL and persists the PKCE verifier next to the
  token. The owner opens the URL in any signed-in browser, approves, and
  copies the ``code`` value out of the ``http://localhost:8765/?code=...``
  address the browser is redirected to. The flow is finished either by
  pasting the code at the prompt in the same run, or later with:

      python -m agents.upload_watcher --auth --code CODE --channel KEY

  --auth then verifies the channel via ``channels.list(mine=true)``,
  persists the confirmed channel_id into the config, and saves a
  per-channel token to the ``oauth.token_file`` path from the config.
  Non-interactive runs (--once / --loop) only ever *load* that token;
  they never prompt.

CLI:
  python -m agents.upload_watcher --once   [--channel KEY] [--db PATH]
  python -m agents.upload_watcher --loop   [--channel KEY]
  python -m agents.upload_watcher --auth   [--channel KEY] [--code CODE]
  python -m agents.upload_watcher --auth --reauth [--channel KEY]
      (force a fresh authorization URL even when a token already
      exists — needed when the config's scopes grow, e.g. Step 6
      adding youtube.force-ssl for the publisher)
  python -m agents.upload_watcher --video VIDEO_ID [--channel KEY]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote
from typing import Any, Iterable, Optional, Protocol

try:  # package import (python -m agents.upload_watcher)
    from .channel_manager import ChannelManager, ConfigError
except ImportError:  # direct script execution
    from channel_manager import ChannelManager, ConfigError  # type: ignore

# ---------------------------------------------------------------------------
# Job state machine (DESIGN-CHATGPT-v2.md §1.3)
# ---------------------------------------------------------------------------

JOB_STATES = (
    "DETECTED", "WAITING", "ANALYZING", "RESEARCHING", "SCORING",
    "GENERATING", "VALIDATING", "APPROVAL_PENDING", "APPLYING",
    "VERIFIED", "FAILED",
)

# Allowed forward transitions. FAILED is reachable from every state and is
# handled specially in transition_job().
_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "DETECTED": ("WAITING",),
    "WAITING": ("ANALYZING",),
    "ANALYZING": ("RESEARCHING",),
    "RESEARCHING": ("SCORING",),
    "SCORING": ("GENERATING",),
    "GENERATING": ("VALIDATING",),
    "VALIDATING": ("APPROVAL_PENDING", "APPLYING"),  # APPLYING = auto modes
    "APPROVAL_PENDING": ("APPLYING",),
    "APPLYING": ("VERIFIED",),
    "VERIFIED": (),
    "FAILED": ("DETECTED",),  # manual requeue after a fix
}

INITIAL_STATE = "DETECTED"


class StateTransitionError(ValueError):
    """Raised on an illegal job-state transition."""


class AuthRequiredError(RuntimeError):
    """No usable OAuth token — the owner must run --auth interactively."""


class AuthSetupError(RuntimeError):
    """OAuth client secrets missing/misconfigured — setup step required."""


class ChannelMismatchError(RuntimeError):
    """The authenticated channel is not the channel in the config."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# SQLite registry: known videos + jobs (DESIGN §1.3, §5 rules 1 & 4)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_state (
    channel_key   TEXT PRIMARY KEY,
    channel_id    TEXT,
    baseline_done INTEGER NOT NULL DEFAULT 0,
    baseline_at   TEXT,
    last_poll_at  TEXT
);
CREATE TABLE IF NOT EXISTS videos (
    channel_key    TEXT NOT NULL,
    video_id       TEXT NOT NULL,
    title          TEXT,
    privacy_status TEXT,
    published_at   TEXT,
    origin         TEXT NOT NULL DEFAULT 'detected',  -- baseline|detected|manual
    first_seen_at  TEXT NOT NULL,
    PRIMARY KEY (channel_key, video_id)
);
CREATE TABLE IF NOT EXISTS jobs (
    job_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_key   TEXT NOT NULL,
    video_id      TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'DETECTED',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    error         TEXT,
    UNIQUE (channel_key, video_id)
);
CREATE TABLE IF NOT EXISTS job_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     INTEGER NOT NULL,
    from_state TEXT,
    to_state   TEXT NOT NULL,
    at         TEXT NOT NULL,
    note       TEXT
);
"""


class VideoRegistry:
    """SQLite-backed registry of known videos and their SEO jobs."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- channel state ---------------------------------------------------------
    def _channel_row(self, channel_key: str) -> sqlite3.Row:
        self.conn.execute(
            "INSERT OR IGNORE INTO channel_state (channel_key) VALUES (?)",
            (channel_key,),
        )
        self.conn.commit()
        return self.conn.execute(
            "SELECT * FROM channel_state WHERE channel_key = ?", (channel_key,)
        ).fetchone()

    def baseline_done(self, channel_key: str) -> bool:
        return bool(self._channel_row(channel_key)["baseline_done"])

    def mark_baseline_done(self, channel_key: str, channel_id: Optional[str]) -> None:
        self.conn.execute(
            "UPDATE channel_state SET baseline_done = 1, baseline_at = ?, "
            "channel_id = COALESCE(?, channel_id) WHERE channel_key = ?",
            (_utcnow(), channel_id, channel_key),
        )
        self.conn.commit()

    def touch_poll(self, channel_key: str) -> None:
        self.conn.execute(
            "UPDATE channel_state SET last_poll_at = ? WHERE channel_key = ?",
            (_utcnow(), channel_key),
        )
        self.conn.commit()

    # -- videos ------------------------------------------------------------------
    def is_known(self, channel_key: str, video_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM videos WHERE channel_key = ? AND video_id = ?",
            (channel_key, video_id),
        ).fetchone() is not None

    def _insert_video(self, channel_key: str, video: dict[str, Any], origin: str) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO videos "
            "(channel_key, video_id, title, privacy_status, published_at, origin, first_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                channel_key,
                video["video_id"],
                video.get("title"),
                video.get("privacy_status"),
                video.get("published_at"),
                origin,
                _utcnow(),
            ),
        )
        return cur.rowcount == 1

    def register_baseline(self, channel_key: str,
                          videos: Iterable[dict[str, Any]]) -> int:
        """Register existing videos as known WITHOUT creating jobs.

        Returns how many were newly registered.
        """
        added = 0
        for video in videos:
            if self._insert_video(channel_key, video, origin="baseline"):
                added += 1
        self.conn.commit()
        return added

    # -- jobs ----------------------------------------------------------------------
    def register_new_video(self, channel_key: str, video: dict[str, Any],
                           origin: str = "detected") -> Optional[dict[str, Any]]:
        """Register a new video and create its job in DETECTED state.

        Returns the job dict, or None if the video was already known
        (dedupe on video_id — a video can never get a second job).
        """
        if not self._insert_video(channel_key, video, origin=origin):
            self.conn.commit()
            return None
        now = _utcnow()
        cur = self.conn.execute(
            "INSERT INTO jobs (channel_key, video_id, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (channel_key, video["video_id"], INITIAL_STATE, now, now),
        )
        job_id = cur.lastrowid
        self.conn.execute(
            "INSERT INTO job_events (job_id, from_state, to_state, at, note) "
            "VALUES (?, NULL, ?, ?, ?)",
            (job_id, INITIAL_STATE, now, f"registered via {origin}"),
        )
        self.conn.commit()
        return self.get_job(channel_key, video["video_id"])

    def get_job(self, channel_key: str, video_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE channel_key = ? AND video_id = ?",
            (channel_key, video_id),
        ).fetchone()
        return dict(row) if row else None

    def get_video_record(self, channel_key: str,
                         video_id: str) -> Optional[dict[str, Any]]:
        """The registry row for one known video, or None."""
        row = self.conn.execute(
            "SELECT * FROM videos WHERE channel_key = ? AND video_id = ?",
            (channel_key, video_id),
        ).fetchone()
        return dict(row) if row else None

    def list_videos(self, channel_key: str) -> list[dict[str, Any]]:
        """All known video rows for a channel (channel intelligence input)."""
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM videos WHERE channel_key = ? ORDER BY published_at",
            (channel_key,))]

    def ensure_job(self, channel_key: str, video: dict[str, Any],
                   origin: str = "manual") -> dict[str, Any]:
        """Return the job for a video, creating it (DETECTED) if missing.

        Unlike register_new_video this also works for an already-known
        video (e.g. a baseline video a human explicitly asks to process —
        DESIGN §1.2: back-catalogue work only on an explicit instruction).
        """
        job = self.get_job(channel_key, video["video_id"])
        if job is not None:
            return job
        self._insert_video(channel_key, video, origin=origin)
        now = _utcnow()
        cur = self.conn.execute(
            "INSERT INTO jobs (channel_key, video_id, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (channel_key, video["video_id"], INITIAL_STATE, now, now),
        )
        job_id = cur.lastrowid
        self.conn.execute(
            "INSERT INTO job_events (job_id, from_state, to_state, at, note) "
            "VALUES (?, NULL, ?, ?, ?)",
            (job_id, INITIAL_STATE, now, f"job ensured via {origin}"),
        )
        self.conn.commit()
        return self.get_job(channel_key, video["video_id"])

    def transition_job(self, channel_key: str, video_id: str, to_state: str,
                       note: Optional[str] = None,
                       error: Optional[str] = None) -> dict[str, Any]:
        """Move a job to a new state, enforcing the state machine."""
        if to_state not in JOB_STATES:
            raise StateTransitionError(f"unknown job state '{to_state}'")
        job = self.get_job(channel_key, video_id)
        if job is None:
            raise StateTransitionError(
                f"no job for video {video_id} on channel {channel_key}")
        from_state = job["state"]
        allowed = _TRANSITIONS.get(from_state, ())
        if to_state != "FAILED" and to_state not in allowed:
            raise StateTransitionError(
                f"illegal transition {from_state} -> {to_state} "
                f"(allowed: {', '.join(allowed) or 'none'})")
        now = _utcnow()
        self.conn.execute(
            "UPDATE jobs SET state = ?, updated_at = ?, error = ? WHERE job_id = ?",
            (to_state, now, error if to_state == "FAILED" else job["error"],
             job["job_id"]),
        )
        self.conn.execute(
            "INSERT INTO job_events (job_id, from_state, to_state, at, note) "
            "VALUES (?, ?, ?, ?, ?)",
            (job["job_id"], from_state, to_state, now, note),
        )
        self.conn.commit()
        return self.get_job(channel_key, video_id)

    # -- reporting -------------------------------------------------------------------
    def counts(self, channel_key: str) -> dict[str, int]:
        videos = self.conn.execute(
            "SELECT COUNT(*) AS n FROM videos WHERE channel_key = ?",
            (channel_key,)).fetchone()["n"]
        jobs = self.conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE channel_key = ?",
            (channel_key,)).fetchone()["n"]
        return {"known_videos": videos, "jobs": jobs}


# ---------------------------------------------------------------------------
# Privacy filter (config-driven; watcher never changes visibility)
# ---------------------------------------------------------------------------

def should_process(privacy_status: Optional[str], cfg: dict[str, Any]) -> bool:
    auto = cfg["automation"]
    status = (privacy_status or "").lower()
    if status == "private":
        return bool(auto["process_private"])
    if status == "unlisted":
        return bool(auto["process_unlisted"])
    return True  # public (or unknown in manual mode) is always processed


# ---------------------------------------------------------------------------
# YouTube Data API client — protocol + Google implementation
# ---------------------------------------------------------------------------

class YouTubeService(Protocol):
    """Minimal surface the watcher needs (easy to fake in tests)."""

    def get_my_channel(self) -> dict[str, Any]:
        """{'channel_id': str, 'uploads_playlist_id': str} for the token owner."""
        ...

    def list_uploads_page(self, uploads_playlist_id: str,
                          page_token: Optional[str] = None) -> dict[str, Any]:
        """{'videos': [ {video_id, title, privacy_status, published_at} ],
            'next_page_token': str | None}"""
        ...


class RequestsYouTubeClient:
    """YouTube Data API v3 client over plain HTTPS via ``requests``.

    Why not google-api-python-client? That library talks through
    httplib2, which mishandles this VM's egress proxy (http_proxy /
    https_proxy env vars) and dies with ``SSL: WRONG_VERSION_NUMBER``;
    ``requests`` handles the same proxy correctly. Auth still uses
    google-auth credentials loaded from the saved token file (refreshed
    through google.auth.transport.requests, which is also requests-based).
    """

    API_BASE = "https://www.googleapis.com/youtube/v3"

    def __init__(self, credentials: Any) -> None:
        # Imported lazily so the module (and its tests) work without the
        # libraries installed; see requirements.txt.
        import requests  # type: ignore

        self._creds = credentials
        self._session = requests.Session()

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        if not self._creds.valid:
            # In-memory refresh (build_credentials already persisted any
            # refresh it performed when the token was loaded).
            from google.auth.transport.requests import Request  # type: ignore

            self._creds.refresh(Request())
        resp = self._session.get(
            f"{self.API_BASE}/{path}",
            params={k: v for k, v in params.items() if v is not None},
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

    def get_my_channel(self) -> dict[str, Any]:
        resp = self._get("channels", {"part": "id,contentDetails",
                                      "mine": "true"})
        items = resp.get("items") or []
        if not items:
            raise ChannelMismatchError(
                "channels.list(mine=true) returned no channel for this token")
        item = items[0]
        uploads = (item.get("contentDetails", {})
                   .get("relatedPlaylists", {}).get("uploads"))
        if not uploads:
            raise ChannelMismatchError("channel has no uploads playlist")
        return {"channel_id": item["id"], "uploads_playlist_id": uploads}

    def list_uploads_page(self, uploads_playlist_id: str,
                          page_token: Optional[str] = None) -> dict[str, Any]:
        resp = self._get("playlistItems", {
            "part": "snippet,contentDetails,status",
            "playlistId": uploads_playlist_id,
            "maxResults": 50,
            "pageToken": page_token,
        })
        videos = []
        for item in resp.get("items", []):
            details = item.get("contentDetails", {})
            snippet = item.get("snippet", {})
            video_id = details.get("videoId") or (
                snippet.get("resourceId", {}).get("videoId"))
            if not video_id:
                continue
            videos.append({
                "video_id": video_id,
                "title": snippet.get("title"),
                "privacy_status": (item.get("status", {})
                                   .get("privacyStatus")),
                "published_at": details.get("videoPublishedAt")
                                or snippet.get("publishedAt"),
            })
        return {"videos": videos, "next_page_token": resp.get("nextPageToken")}

    def get_video(self, video_id: str) -> Optional[dict[str, Any]]:
        resp = self._get("videos", {"part": "snippet,status", "id": video_id})
        items = resp.get("items") or []
        if not items:
            return None
        item = items[0]
        return {
            "video_id": item["id"],
            "title": item.get("snippet", {}).get("title"),
            "privacy_status": item.get("status", {}).get("privacyStatus"),
            "published_at": item.get("snippet", {}).get("publishedAt"),
        }


# ---------------------------------------------------------------------------
# OAuth credential handling
# ---------------------------------------------------------------------------

def build_credentials(cfg: dict[str, Any]) -> Any:
    """Load the per-channel OAuth credentials (never prompts).

    Only loads/refreshes the saved token; raises AuthRequiredError if
    there is no usable token. Creating a token is the --auth flow's job
    (start_auth / finish_auth below).
    """
    try:
        from google.auth.transport.requests import Request  # type: ignore
        from google.oauth2.credentials import Credentials  # type: ignore
    except ImportError as exc:
        raise AuthSetupError(
            "Google client libraries are not installed. Run: "
            "pip install -r requirements.txt  (see README-STEP1.md)"
        ) from exc

    scopes = cfg["oauth"]["scopes"]
    token_path = Path(cfg["_paths"]["token_file"])

    creds = None
    if token_path.is_file():
        creds = Credentials.from_authorized_user_file(str(token_path), scopes)
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            _save_token(token_path, creds)
        if creds and not creds.valid:
            creds = None  # unusable — fall through

    if creds is not None:
        return creds

    raise AuthRequiredError(
        f"No usable OAuth token at {token_path}. The channel owner must "
        f"authorize once:  python -m agents.upload_watcher --auth "
        f"--channel {cfg['channel_key']}  (prints a URL; finish with "
        f"--auth --code <CODE>)")


# Loopback redirect for the manual copy-paste flow. The OAuth client is a
# "Desktop app" client, for which Google accepts any loopback port;
# http://localhost:8765/ is the same redirect the user's other agent
# (telegram-to-youtube-agent/oauth_helper.py) already uses successfully.
AUTH_REDIRECT_URI = "http://localhost:8765/"


def _pending_auth_path(cfg: dict[str, Any]) -> Path:
    token_path = Path(cfg["_paths"]["token_file"])
    return token_path.parent / f".{cfg['channel_key']}_oauth_pending.json"


def _new_auth_flow(cfg: dict[str, Any]) -> Any:
    try:
        from google_auth_oauthlib.flow import Flow  # type: ignore
    except ImportError as exc:
        raise AuthSetupError(
            "Google client libraries are not installed. Run: "
            "pip install -r requirements.txt  (see README-STEP1.md)"
        ) from exc
    secrets_path = Path(cfg["_paths"]["client_secrets_file"])
    if not secrets_path.is_file():
        raise AuthSetupError(
            f"OAuth client secrets not found at {secrets_path}. Create a "
            "Google Cloud project, enable 'YouTube Data API v3', create an "
            "OAuth client of type 'Desktop app', download its JSON to that "
            "path, then re-run --auth. (Full steps: README-STEP1.md.) "
            "NOTE: keep the Cloud project 'Published' (not 'Testing') or "
            "refresh tokens expire after 7 days.")
    return Flow.from_client_secrets_file(
        str(secrets_path), scopes=cfg["oauth"]["scopes"],
        redirect_uri=AUTH_REDIRECT_URI)


def start_auth(cfg: dict[str, Any]) -> str:
    """Begin the manual OAuth flow; returns the authorization URL.

    The PKCE verifier + state are persisted (chmod 600) next to the token
    so a later process can finish the exchange with --auth --code <CODE>.
    """
    flow = _new_auth_flow(cfg)
    url, state = flow.authorization_url(
        access_type="offline", prompt="consent", include_granted_scopes="true")
    pending = _pending_auth_path(cfg)
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text(
        json.dumps({"code_verifier": flow.code_verifier, "state": state}),
        encoding="utf-8")
    try:
        pending.chmod(0o600)
    except OSError:
        pass
    return url


def finish_auth(cfg: dict[str, Any], code: str) -> Any:
    """Exchange an authorization code for credentials; saves the token."""
    pending = _pending_auth_path(cfg)
    if not pending.is_file():
        raise AuthSetupError(
            "No pending OAuth flow for this channel — run --auth first to "
            "generate the authorization URL, approve it, then re-run with "
            "--auth --code <CODE>.")
    flow = _new_auth_flow(cfg)
    saved = json.loads(pending.read_text(encoding="utf-8"))
    flow.code_verifier = saved["code_verifier"]
    # Codes copied from the redirect address bar may still be URL-encoded
    # (e.g. %2F for '/'); unquoting is a no-op for an already-decoded code.
    code = unquote(code.strip())
    try:
        flow.fetch_token(code=code)
    except Exception as exc:
        raise AuthSetupError(
            f"Authorization-code exchange failed ({exc}). Codes are "
            "single-use and expire quickly — re-run --auth for a fresh URL."
        ) from exc
    creds = flow.credentials
    _save_token(Path(cfg["_paths"]["token_file"]), creds)
    pending.unlink(missing_ok=True)
    return creds


def _save_token(token_path: Path, creds: Any) -> None:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    try:
        token_path.chmod(0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Watcher
# ---------------------------------------------------------------------------

class UploadWatcher:
    def __init__(self, cfg: dict[str, Any], registry: VideoRegistry,
                 service: YouTubeService) -> None:
        self.cfg = cfg
        self.channel_key = cfg["channel_key"]
        self.registry = registry
        self.service = service

    def _fetch_all_uploads(self, uploads_playlist_id: str) -> list[dict[str, Any]]:
        videos: list[dict[str, Any]] = []
        token: Optional[str] = None
        while True:
            page = self.service.list_uploads_page(uploads_playlist_id, token)
            videos.extend(page["videos"])
            token = page.get("next_page_token")
            if not token:
                return videos

    def poll_once(self) -> dict[str, Any]:
        """One polling pass. Returns a summary dict.

        First pass for the channel = baseline registration (no jobs).
        Later passes create exactly one DETECTED job per new video.
        """
        info = self.service.get_my_channel()
        channel_id = info["channel_id"]

        # Safety Rule 2 (validate before anything else): if the config
        # already knows its channel ID, the token must belong to it.
        if (ChannelManager.channel_id_confirmed(self.cfg)
                and channel_id != self.cfg["channel_id"]):
            raise ChannelMismatchError(
                f"token belongs to channel {channel_id}, config expects "
                f"{self.cfg['channel_id']} — aborting poll")

        uploads = self._fetch_all_uploads(info["uploads_playlist_id"])
        self.registry.touch_poll(self.channel_key)

        if not self.registry.baseline_done(self.channel_key):
            added = self.registry.register_baseline(self.channel_key, uploads)
            self.registry.mark_baseline_done(self.channel_key, channel_id)
            return {
                "channel_key": self.channel_key,
                "channel_id": channel_id,
                "baseline": True,
                "registered_known": added,
                "new_jobs": 0,
                "skipped_by_privacy": 0,
            }

        new_jobs = 0
        skipped = 0
        for video in uploads:
            if self.registry.is_known(self.channel_key, video["video_id"]):
                continue
            if not should_process(video.get("privacy_status"), self.cfg):
                skipped += 1  # not registered: re-checked next poll in case
                continue        # its privacy changes to a processed status
            if self.registry.register_new_video(
                    self.channel_key, video, origin="detected") is not None:
                new_jobs += 1

        return {
            "channel_key": self.channel_key,
            "channel_id": channel_id,
            "baseline": False,
            "registered_known": 0,
            "new_jobs": new_jobs,
            "skipped_by_privacy": skipped,
        }

    def add_manual_video(self, video_id: str,
                         service_video: Optional[dict[str, Any]] = None
                         ) -> Optional[dict[str, Any]]:
        """Manual mode (--video): register one video + job, no polling."""
        video = service_video or {
            "video_id": video_id, "title": None,
            "privacy_status": None, "published_at": None,
        }
        return self.registry.register_new_video(
            self.channel_key, video, origin="manual")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _open_registry(cfg: dict[str, Any], db_override: Optional[str]) -> VideoRegistry:
    return VideoRegistry(db_override or cfg["_paths"]["database_file"])


def _persist_channel_id(cm: ChannelManager, cfg: dict[str, Any],
                        summary: dict[str, Any]) -> None:
    """Write the API-verified channel ID back into the config file.

    Only the first successful poll needs this (--auth does the same via
    _cmd_auth); afterwards the config ID is confirmed and poll_once's
    mismatch check guards it.
    """
    if not ChannelManager.channel_id_confirmed(cfg):
        cm.set_channel_id(cfg["channel_key"], summary["channel_id"])
        cfg["channel_id"] = summary["channel_id"]


def _prompt_for_code(cfg: dict[str, Any]) -> Any:
    """Start a fresh flow, print its URL, and read the pasted code.

    Returns the exchanged credentials, or None when the operator
    stopped at the prompt (the pending flow stays saved on disk, so
    the exchange can be finished later with --auth --code <CODE>).
    """
    url = start_auth(cfg)
    print("1) Open this URL in a browser signed in as the channel "
          f"owner ({cfg['owner_account']}):")
    print()
    print(url)
    print()
    print("2) Approve access. The browser is then redirected to an")
    print(f"   {AUTH_REDIRECT_URI}?code=... address that cannot load")
    print("   (nothing listens there) — copy the 'code' value from")
    print("   the address bar.")
    print("3) Paste it below, or finish later with:")
    print(f"   python -m agents.upload_watcher --auth --code <CODE> "
          f"--channel {cfg['channel_key']}")
    print()
    try:
        entered = input("Authorization code (blank to stop): ").strip()
    except EOFError:
        entered = ""
    if not entered:
        print("Stopped — pending flow saved; finish with "
              "--auth --code <CODE>.")
        return None
    return finish_auth(cfg, entered)


def _cmd_auth(cm: ChannelManager, cfg: dict[str, Any],
              code: Optional[str] = None, force: bool = False) -> int:
    if code:
        # Second half of the manual flow: exchange the pasted code.
        creds = finish_auth(cfg, code)
    elif force:
        # --reauth: mint a fresh authorization URL even though a token
        # already exists (scope upgrades — the old token cannot gain
        # scopes by refreshing; only a new consent grants them).
        creds = _prompt_for_code(cfg)
        if creds is None:
            return 3
    else:
        try:
            creds = build_credentials(cfg)  # already authorized: verify only
        except AuthRequiredError:
            creds = _prompt_for_code(cfg)
            if creds is None:
                return 3
    client = RequestsYouTubeClient(creds)
    info = client.get_my_channel()
    channel_id = info["channel_id"]
    if ChannelManager.channel_id_confirmed(cfg):
        if channel_id != cfg["channel_id"]:
            raise ChannelMismatchError(
                f"authenticated channel {channel_id} != config "
                f"{cfg['channel_id']}")
        print(f"OAuth OK — channel confirmed: {channel_id}")
    else:
        cm.set_channel_id(cfg["channel_key"], channel_id)
        print(f"OAuth OK — channel identified and saved to config: {channel_id}")
    print(f"Uploads playlist: {info['uploads_playlist_id']}")
    print(f"Token saved to: {cfg['_paths']['token_file']}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="upload_watcher",
        description="Upload Watcher — Step 1 (DESIGN-CHATGPT-v2.md)")
    parser.add_argument("--channel", default="gagan_fan_club",
                        help="channel key (config file name in config/channels/)")
    parser.add_argument("--db", default=None,
                        help="override SQLite database path")
    parser.add_argument("--code", default=None, metavar="CODE",
                        help="with --auth: authorization code copied from "
                             "the localhost redirect URL")
    parser.add_argument("--reauth", action="store_true",
                        help="with --auth: force a fresh authorization "
                             "URL even if a token already exists "
                             "(required after the config's scopes grow)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--auth", action="store_true",
                      help="OAuth sign-in (owner only): prints a URL, "
                           "then accepts --code")
    mode.add_argument("--once", action="store_true", help="run a single poll")
    mode.add_argument("--loop", action="store_true",
                      help="poll forever at the config interval")
    mode.add_argument("--video", metavar="VIDEO_ID",
                      help="manual mode: register one video + job (no API poll)")
    args = parser.parse_args(argv)

    cm = ChannelManager()
    try:
        cfg = cm.load(args.channel)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    try:
        if args.auth:
            return _cmd_auth(cm, cfg, code=args.code, force=args.reauth)

        registry = _open_registry(cfg, args.db)
        try:
            if args.video:
                job = UploadWatcher(cfg, registry, service=None) \
                    .add_manual_video(args.video)
                if job is None:
                    print(f"video {args.video} is already known — no job created")
                else:
                    print(f"job #{job['job_id']} created for {args.video} "
                          f"in state {job['state']}")
                return 0

            creds = build_credentials(cfg)
            watcher = UploadWatcher(cfg, registry, RequestsYouTubeClient(creds))
            if args.once:
                summary = watcher.poll_once()
                _persist_channel_id(cm, cfg, summary)
                print(json.dumps(summary, indent=2))
                return 0
            # --loop
            interval = cfg["automation"]["poll_interval_minutes"] * 60
            print(f"polling every {interval // 60} min — Ctrl-C to stop")
            while True:
                summary = watcher.poll_once()
                _persist_channel_id(cm, cfg, summary)
                print(json.dumps(summary))
                time.sleep(interval)
        finally:
            registry.close()
    except (AuthRequiredError, AuthSetupError, ChannelMismatchError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
