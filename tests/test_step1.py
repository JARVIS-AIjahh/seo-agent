"""Step 1 unit tests — no credentials, no network.

Covers (DESIGN-CHATGPT-v2.md §6, Step 1 verification):
  * Channel Manager: real config loads + validates; bad configs rejected.
  * Upload Watcher: baseline registration creates ZERO jobs; later polls
    create exactly ONE job per new video; dedupe holds across polls and
    pages; privacy filter honoured; state machine enforced; channel-ID
    mismatch aborts the poll.

Run:  ./venv/bin/python -m pytest tests/test_step1.py -q
  or: ./venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.channel_manager import ChannelManager, ConfigError, validate_config
from agents.upload_watcher import (
    ChannelMismatchError,
    StateTransitionError,
    UploadWatcher,
    VideoRegistry,
    should_process,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def make_video(n: int, privacy: str = "public") -> dict:
    return {
        "video_id": f"VID{n:04d}",
        "title": f"Class - {n} || Percentage By Gagan Pratap",
        "privacy_status": privacy,
        "published_at": "2026-11-30T10:00:00Z",
    }


class FakeYouTubeService:
    """Mimics YouTubeService with paged fake playlist data."""

    def __init__(self, channel_id: str = "UC_FAKE_CHANNEL",
                 page_size: int = 2) -> None:
        self.channel_id = channel_id
        self.page_size = page_size
        self.videos: list[dict] = []

    def get_my_channel(self) -> dict:
        return {"channel_id": self.channel_id,
                "uploads_playlist_id": "UU_FAKE_UPLOADS"}

    def list_uploads_page(self, uploads_playlist_id: str,
                          page_token: str | None = None) -> dict:
        start = int(page_token) if page_token else 0
        chunk = self.videos[start:start + self.page_size]
        nxt = start + self.page_size
        return {
            "videos": chunk,
            "next_page_token": str(nxt) if nxt < len(self.videos) else None,
        }


# ---------------------------------------------------------------------------
# Channel Manager tests
# ---------------------------------------------------------------------------

class TestChannelManager(unittest.TestCase):
    def setUp(self) -> None:
        self.cm = ChannelManager()
        self.cfg = self.cm.load("gagan_fan_club")

    def test_real_config_loads(self) -> None:
        self.assertEqual(self.cfg["channel_name"], "GAGAN FAN CLUB 2.0")
        self.assertEqual(self.cfg["owner_account"], "owner@example.com")
        # Post-live expectation: Step 1 OAuth completed on 2026-12-01 and
        # the real channel ID is confirmed in the config.
        self.assertTrue(ChannelManager.channel_id_confirmed(self.cfg))
        self.assertEqual(self.cfg["channel_id"], "YOUR_CHANNEL_ID")
        self.assertEqual(self.cfg["automation"]["poll_interval_minutes"], 5)
        self.assertTrue(self.cfg["automation"]["process_unlisted"])
        self.assertFalse(self.cfg["automation"]["process_private"])
        self.assertEqual(self.cfg["seo"]["scoring_model"], "VIRAL-SCORE-v1")
        # token path is per-channel and under config/ — never the tg-yt token
        self.assertIn("seo-agent", self.cfg["_paths"]["token_file"])
        self.assertNotIn("tg-yt-agent", self.cfg["_paths"]["token_file"])

    def test_missing_channel_raises(self) -> None:
        with self.assertRaises(ConfigError):
            self.cm.load("no_such_channel")

    def test_auto_publish_true_rejected(self) -> None:
        bad = copy.deepcopy(self.cfg)
        bad["automation"]["auto_publish"] = True
        with self.assertRaises(ConfigError):
            validate_config(bad)

    def test_missing_key_rejected(self) -> None:
        bad = copy.deepcopy(self.cfg)
        del bad["topic_keywords"]
        with self.assertRaises(ConfigError):
            validate_config(bad)

    def test_oversized_limits_rejected(self) -> None:
        bad = copy.deepcopy(self.cfg)
        bad["seo"]["max_tag_characters"] = 900
        with self.assertRaises(ConfigError):
            validate_config(bad)

    def test_set_channel_id_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(self.cm.config_path("gagan_fan_club"))
            dst_dir = Path(tmp)
            (dst_dir / "gagan_fan_club.json").write_text(
                src.read_text(encoding="utf-8"), encoding="utf-8")
            cm2 = ChannelManager(channels_dir=dst_dir,
                                 project_root=Path(tmp))
            updated = cm2.set_channel_id("gagan_fan_club", "UC_REAL_123")
            self.assertTrue(ChannelManager.channel_id_confirmed(updated))
            self.assertEqual(updated["channel_id"], "UC_REAL_123")
            with self.assertRaises(ConfigError):
                cm2.set_channel_id("gagan_fan_club", "TO_BE_CONFIRMED")


# ---------------------------------------------------------------------------
# Upload Watcher tests
# ---------------------------------------------------------------------------

class TestUploadWatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "viral_seo.db"
        self.registry = VideoRegistry(self.db)
        self.cfg = ChannelManager().load("gagan_fan_club")
        # The real config now carries the confirmed channel ID, so the
        # fake service must report that same ID — otherwise the (correct)
        # channel-mismatch guard aborts every poll.
        self.service = FakeYouTubeService(channel_id=self.cfg["channel_id"])
        self.watcher = UploadWatcher(self.cfg, self.registry, self.service)

    def tearDown(self) -> None:
        self.registry.close()
        self.tmp.cleanup()

    def test_baseline_registers_without_jobs(self) -> None:
        self.service.videos = [make_video(i) for i in range(5)]
        summary = self.watcher.poll_once()
        self.assertTrue(summary["baseline"])
        self.assertEqual(summary["registered_known"], 5)
        self.assertEqual(summary["new_jobs"], 0)
        counts = self.registry.counts("gagan_fan_club")
        self.assertEqual(counts, {"known_videos": 5, "jobs": 0})
        # polling again over the same data changes nothing
        summary2 = self.watcher.poll_once()
        self.assertFalse(summary2["baseline"])
        self.assertEqual(summary2["new_jobs"], 0)

    def test_new_video_creates_exactly_one_job(self) -> None:
        self.service.videos = [make_video(i) for i in range(3)]
        self.watcher.poll_once()  # baseline
        self.service.videos.append(make_video(99, privacy="unlisted"))
        summary = self.watcher.poll_once()
        self.assertEqual(summary["new_jobs"], 1)
        job = self.registry.get_job("gagan_fan_club", "VID0099")
        self.assertIsNotNone(job)
        self.assertEqual(job["state"], "DETECTED")
        # dedupe: further polls never create a second job
        self.assertEqual(self.watcher.poll_once()["new_jobs"], 0)
        self.assertEqual(self.registry.counts("gagan_fan_club")["jobs"], 1)

    def test_private_video_skipped_by_default(self) -> None:
        self.service.videos = [make_video(1)]
        self.watcher.poll_once()  # baseline
        self.service.videos.append(make_video(2, privacy="private"))
        summary = self.watcher.poll_once()
        self.assertEqual(summary["new_jobs"], 0)
        self.assertEqual(summary["skipped_by_privacy"], 1)
        self.assertIsNone(self.registry.get_job("gagan_fan_club", "VID0002"))

    def test_manual_mode(self) -> None:
        job = self.watcher.add_manual_video("MANUAL01")
        self.assertEqual(job["state"], "DETECTED")
        self.assertIsNone(self.watcher.add_manual_video("MANUAL01"))

    def test_channel_mismatch_aborts(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["channel_id"] = "UC_EXPECTED"
        bad_service = FakeYouTubeService(channel_id="UC_SOMEONE_ELSE")
        watcher = UploadWatcher(cfg, self.registry, bad_service)
        bad_service.videos = [make_video(1)]
        with self.assertRaises(ChannelMismatchError):
            watcher.poll_once()

    def test_should_process_matrix(self) -> None:
        self.assertTrue(should_process("public", self.cfg))
        self.assertTrue(should_process("unlisted", self.cfg))
        self.assertFalse(should_process("private", self.cfg))


class TestStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.registry = VideoRegistry(Path(self.tmp.name) / "db.sqlite")
        self.registry.register_new_video(
            "gagan_fan_club", make_video(1), origin="manual")

    def tearDown(self) -> None:
        self.registry.close()
        self.tmp.cleanup()

    def test_happy_path_full_chain(self) -> None:
        chain = ["WAITING", "ANALYZING", "RESEARCHING", "SCORING",
                 "GENERATING", "VALIDATING", "APPROVAL_PENDING",
                 "APPLYING", "VERIFIED"]
        for state in chain:
            job = self.registry.transition_job("gagan_fan_club", "VID0001", state)
            self.assertEqual(job["state"], state)

    def test_illegal_jump_rejected(self) -> None:
        with self.assertRaises(StateTransitionError):
            self.registry.transition_job("gagan_fan_club", "VID0001", "APPLYING")

    def test_failed_reachable_from_anywhere_and_requeue(self) -> None:
        self.registry.transition_job("gagan_fan_club", "VID0001", "FAILED",
                                     error="boom")
        job = self.registry.get_job("gagan_fan_club", "VID0001")
        self.assertEqual(job["state"], "FAILED")
        self.assertEqual(job["error"], "boom")
        job = self.registry.transition_job("gagan_fan_club", "VID0001", "DETECTED")
        self.assertEqual(job["state"], "DETECTED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
