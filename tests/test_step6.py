"""Step 6 unit tests — no credentials, no network, no live writes.

Covers (DESIGN-CHATGPT-v2.md §1.8, §1.9, §1.10, §4 Mode 1,
§5 rules 2-3, §6 Step 6 verification), all against a FAKED API
transport implementing the PublishService protocol:

  * Approval gate: --apply refuses without a recorded approval;
    approval itself refuses without a PASSING audit, in the wrong
    job state, or for a pack whose content changed after approval
    (approvals bind to the pack fingerprint).
  * Snapshot-before-write: the pre-apply snapshot exists in the DB
    at the moment the (fake) update call happens, and holds the
    exact pre-write resource.
  * Field preservation: categoryId / defaultLanguage / channelId and
    every untouched snippet field survive the apply; the full status
    (incl. privacyStatus) is re-sent unchanged — an Unlisted video
    stays Unlisted.
  * Post-apply verification: an exact match walks the job to
    VERIFIED; a corrupted write lands it in FAILED with the diff;
    an API error mid-apply also lands FAILED, snapshot kept.
  * Validation: a token for the wrong channel, or a video owned by
    another channel, aborts before any write or state change.
  * Rollback: restores the snapshot exactly (verified), snapshots
    the pre-rollback state too, and refuses when no snapshot exists.

Run:  ./venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.channel_manager import ChannelManager
from agents.generator import AuditResult, GeneratorStore, SeoPack
from agents.publisher import (
    PublisherStore,
    Step6Error,
    Step6Pipeline,
)
from agents.upload_watcher import ChannelMismatchError, VideoRegistry

CFG = ChannelManager().load("gagan_fan_club")
KEY = CFG["channel_key"]
VID = "0WY_K69fMao"  # the unlisted test video (fixture id only here)

PACK = SeoPack(
    title="Percentage || SSC Maths || Railway Maths",
    description="📚 Percentage — complete class by Gagan Pratap.",
    tags=["percentage", "ssc maths", "railway maths"],
)

_WALK = ("WAITING", "ANALYZING", "RESEARCHING", "SCORING",
         "GENERATING", "VALIDATING", "APPROVAL_PENDING")


def make_resource(video_id: str = VID, privacy: str = "unlisted",
                  channel_id: str | None = None) -> dict:
    return {
        "id": video_id,
        "kind": "youtube#video",
        "snippet": {
            "title": "HLS ingestion stability test (unlisted)",
            "description": "Old description",
            "tags": ["old tag"],
            "categoryId": "27",
            "defaultLanguage": "hi",
            "channelId": channel_id or CFG["channel_id"],
            "channelTitle": "GAGAN FAN CLUB 2.0",
            "publishedAt": "2026-11-30T00:00:00Z",
        },
        "status": {
            "privacyStatus": privacy,
            "embeddable": True,
            "license": "youtube",
            "publicStatsViewable": True,
        },
    }


class FakePublishService:
    """In-memory PublishService. Records every call; can corrupt or
    fail the update, and run a hook at the moment of the write."""

    def __init__(self, channel_id: str, resource: dict | None):
        self.channel_id = channel_id
        self.resource = copy.deepcopy(resource)
        self.calls: list = []
        self.before_update = None   # callable() run inside the write
        self.corrupt = None         # callable(resource) -> resource
        self.fail_update: Exception | None = None

    def get_my_channel(self) -> dict:
        self.calls.append(("get_my_channel", None))
        return {"channel_id": self.channel_id,
                "uploads_playlist_id": "UUfake"}

    def get_video_resource(self, video_id: str) -> dict | None:
        self.calls.append(("get_video_resource", video_id))
        if self.resource is None or self.resource["id"] != video_id:
            return None
        return copy.deepcopy(self.resource)

    def update_video_resource(self, resource: dict) -> dict:
        self.calls.append(("update", copy.deepcopy(resource)))
        if self.before_update is not None:
            self.before_update()
        if self.fail_update is not None:
            raise self.fail_update
        stored = copy.deepcopy(resource)
        if self.corrupt is not None:
            stored = self.corrupt(stored)
        self.resource = stored
        return copy.deepcopy(stored)

    @property
    def update_calls(self) -> list:
        return [c for c in self.calls if c[0] == "update"]


class Step6Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "test.db")
        self.registry = VideoRegistry(self.db)
        self.gen = GeneratorStore(self.db)
        self.pub = PublisherStore(self.db)
        self.job = self.registry.ensure_job(KEY, {
            "video_id": VID, "title": "HLS ingestion stability test",
            "privacy_status": "unlisted",
            "published_at": "2026-11-30T00:00:00Z"})
        for state in _WALK:
            self.registry.transition_job(KEY, VID, state)
        self.job = self.registry.get_job(KEY, VID)
        self.pack_row = self.gen.save_pack(self.job, "Percentage",
                                           PACK, {"fixture": True})
        self.gen.save_audit(self.pack_row, AuditResult("pass", []))
        self.gen.set_pack_status(self.pack_row["id"], "audit_passed")

    def tearDown(self):
        self.pub.close()
        self.gen.close()
        self.registry.close()
        self.tmp.cleanup()

    def pipeline(self, service=None) -> Step6Pipeline:
        return Step6Pipeline(CFG, self.registry, self.gen, self.pub,
                             service=service)

    def fake(self, **kw) -> FakePublishService:
        return FakePublishService(CFG["channel_id"], make_resource(**kw))

    def state(self) -> str:
        return self.registry.get_job(KEY, VID)["state"]


class TestApprovalGate(Step6Fixture):
    def test_approve_records_and_is_idempotent(self):
        pipe = self.pipeline()
        first = pipe.approve(VID, note="boss ok")
        second = pipe.approve(VID)
        self.assertEqual(first["approval_id"], second["approval_id"])
        rows = self.pub.conn.execute(
            "SELECT COUNT(*) AS n FROM pack_approvals").fetchone()["n"]
        self.assertEqual(rows, 1)

    def test_approve_refused_without_passing_audit(self):
        self.gen.save_audit(self.pack_row, AuditResult(
            "fail", []))  # latest verdict is now FAIL
        with self.assertRaises(Step6Error):
            self.pipeline().approve(VID)

    def test_approve_refused_in_wrong_state(self):
        other = "dQw4w9WgXcQ"
        self.registry.ensure_job(KEY, {
            "video_id": other, "title": "x", "privacy_status": "unlisted",
            "published_at": "2026-11-30T00:00:00Z"})
        with self.assertRaises(Step6Error):
            self.pipeline().approve(other)  # job is DETECTED, no pack

    def test_apply_refused_without_approval(self):
        fake = self.fake()
        with self.assertRaises(Step6Error):
            self.pipeline(fake).apply(VID)
        self.assertEqual(fake.update_calls, [])
        self.assertEqual(self.state(), "APPROVAL_PENDING")

    def test_approval_does_not_transfer_to_changed_pack(self):
        pipe = self.pipeline(self.fake())
        pipe.approve(VID)
        changed = SeoPack(title="Percentage || Bank Exams",
                          description=PACK.description, tags=PACK.tags)
        row = self.gen.save_pack(self.job, "Percentage", changed, {})
        self.gen.save_audit(row, AuditResult("pass", []))
        with self.assertRaises(Step6Error):
            pipe.apply(VID)  # approval was for the OLD content


class TestApply(Step6Fixture):
    def test_snapshot_exists_before_the_write(self):
        fake = self.fake()
        seen = {}

        def hook():
            snap = self.pub.latest_snapshot(KEY, VID, kind="pre_apply")
            seen["snapshot"] = snap

        fake.before_update = hook
        pipe = self.pipeline(fake)
        pipe.approve(VID)
        pipe.apply(VID)
        self.assertIsNotNone(seen["snapshot"])
        self.assertEqual(seen["snapshot"]["resource"], make_resource())

    def test_apply_preserves_fields_and_privacy(self):
        fake = self.fake()
        pipe = self.pipeline(fake)
        pipe.approve(VID)
        summary = pipe.apply(VID)
        self.assertTrue(summary["verified"])
        self.assertEqual(self.state(), "VERIFIED")

        sent = fake.update_calls[0][1]
        self.assertEqual(sent["snippet"]["title"], PACK.title)
        self.assertEqual(sent["snippet"]["description"],
                         PACK.description)
        self.assertEqual(sent["snippet"]["tags"], PACK.tags)
        # Untouched fields re-sent exactly as read (videos.update
        # would otherwise erase them).
        self.assertEqual(sent["snippet"]["categoryId"], "27")
        self.assertEqual(sent["snippet"]["defaultLanguage"], "hi")
        self.assertEqual(sent["snippet"]["channelId"],
                         CFG["channel_id"])
        self.assertEqual(sent["status"], make_resource()["status"])
        self.assertEqual(sent["status"]["privacyStatus"], "unlisted")
        # ...and what is stored on the "server" matches too.
        self.assertEqual(fake.resource["snippet"]["title"], PACK.title)
        self.assertEqual(fake.resource["status"]["privacyStatus"],
                         "unlisted")
        runs = self.pub.list_runs(KEY, VID)
        self.assertEqual([(r["action"], r["status"]) for r in runs],
                         [("apply", "verified")])

    def test_apply_verifies_when_api_returns_tags_sorted(self):
        # Regression for the first live apply of the fixed pack:
        # YouTube's API returns tags sorted alphabetically, not in
        # the order sent, so an order-sensitive comparison reported
        # a mismatch even though every tag was applied exactly.
        fake = self.fake()
        fake.corrupt = lambda r: {**r, "snippet": {
            **r["snippet"], "tags": sorted(r["snippet"]["tags"])}}
        pipe = self.pipeline(fake)
        pipe.approve(VID)
        summary = pipe.apply(VID)
        self.assertTrue(summary["verified"], summary)
        self.assertEqual(self.state(), "VERIFIED")
        self.assertEqual(sorted(fake.resource["snippet"]["tags"]),
                         sorted(PACK.tags))

    def test_verification_mismatch_fails_job(self):
        fake = self.fake()
        fake.corrupt = lambda r: {**r, "snippet": {
            **r["snippet"], "title": "Something else entirely"}}
        pipe = self.pipeline(fake)
        pipe.approve(VID)
        summary = pipe.apply(VID)
        self.assertFalse(summary["verified"])
        self.assertTrue(any("title mismatch" in d
                            for d in summary["diffs"]))
        job = self.registry.get_job(KEY, VID)
        self.assertEqual(job["state"], "FAILED")
        self.assertIn("title mismatch", job["error"])

    def test_update_error_fails_job_and_keeps_snapshot(self):
        fake = self.fake()
        fake.fail_update = RuntimeError("HTTP 403 insufficientPermissions")
        pipe = self.pipeline(fake)
        pipe.approve(VID)
        with self.assertRaises(Step6Error):
            pipe.apply(VID)
        self.assertEqual(self.state(), "FAILED")
        self.assertIsNotNone(
            self.pub.latest_snapshot(KEY, VID, kind="pre_apply"))

    def test_wrong_channel_token_refused_before_write(self):
        fake = FakePublishService("UCsomeoneElsesChannel",
                                  make_resource())
        pipe = self.pipeline(fake)
        pipe.approve(VID)
        with self.assertRaises(ChannelMismatchError):
            pipe.apply(VID)
        self.assertEqual(fake.update_calls, [])
        self.assertEqual(self.state(), "APPROVAL_PENDING")

    def test_video_owned_by_other_channel_refused(self):
        fake = self.fake(channel_id="UCsomeoneElsesChannel")
        pipe = self.pipeline(fake)
        pipe.approve(VID)
        with self.assertRaises(ChannelMismatchError):
            pipe.apply(VID)
        self.assertEqual(fake.update_calls, [])
        self.assertEqual(self.state(), "APPROVAL_PENDING")

    def test_apply_refused_from_wrong_state(self):
        fake = self.fake()
        pipe = self.pipeline(fake)
        pipe.approve(VID)
        pipe.apply(VID)  # -> VERIFIED
        with self.assertRaises(Step6Error):
            pipe.apply(VID)  # cannot apply twice


class TestRollback(Step6Fixture):
    def test_rollback_restores_snapshot_exactly(self):
        fake = self.fake()
        pipe = self.pipeline(fake)
        pipe.approve(VID)
        pipe.apply(VID)
        self.assertNotEqual(fake.resource["snippet"]["title"],
                            make_resource()["snippet"]["title"])
        summary = pipe.rollback(VID)
        self.assertTrue(summary["verified"])
        self.assertEqual(fake.resource["snippet"],
                         make_resource()["snippet"])
        self.assertEqual(fake.resource["status"],
                         make_resource()["status"])
        kinds = [s["kind"] for s in self.pub.list_snapshots(KEY, VID)]
        self.assertEqual(kinds, ["pre_apply", "pre_rollback"])
        runs = self.pub.list_runs(KEY, VID)
        self.assertEqual([(r["action"], r["status"]) for r in runs],
                         [("apply", "verified"),
                          ("rollback", "verified")])

    def test_rollback_refused_without_snapshot(self):
        with self.assertRaises(Step6Error):
            self.pipeline(self.fake()).rollback(VID)


if __name__ == "__main__":
    unittest.main()
