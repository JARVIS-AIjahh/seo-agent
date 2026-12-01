"""Step 7 unit tests — no credentials, no network, no live writes.

Covers (DESIGN-CHATGPT-v2.md §1.3, §4 Mode 1, §5 rule 1,
§6 Step 7 verification):

  * Pipeline runner happy path: a watcher-detected job walks
    DETECTED -> WAITING -> ANALYZING -> RESEARCHING -> SCORING ->
    GENERATING -> VALIDATING -> APPROVAL_PENDING using the real
    Step 2-5 pipelines over faked transports, and stops there
    (Mode 1: the runner never approves, never applies).
  * Needs-review: an undetectable topic lands the job in FAILED
    with its needs_review reason and is skipped by later cycles —
    never guessed past.
  * Resume: a job left mid-pipeline (ANALYZING / RESEARCHING /
    SCORING) is continued from its persisted state by a fresh
    runner, without repeating earlier transitions.
  * Eligibility: baseline/manual-origin jobs are never picked up
    automatically (the back catalogue is explicit-instruction work).
  * Feedback: due computation is anchored to Step 6's verified
    apply time — baseline due at apply, then +7/+14/+30 days;
    collection stores the snapshot and removes it from due.
  * Multi-channel: a dummy second channel config loads and the
    watcher + runner instantiate for it with zero code changes.
  * Status: baseline/jobs/approvals/token/warning fields populate
    from a real store layout.

Run:  ./venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.channel_manager import ChannelManager
from agents.competitors import (
    CompetitorEngine,
    CompetitorStore,
    CompetitorVideo,
    SEARCH_LIST_QUOTA_UNITS,
)
from agents.feedback import FeedbackCollector, FeedbackStore
from agents.generator import GeneratorStore, Step5Pipeline
from agents.pipeline import PipelineRunner, Step7Error
from agents.publisher import PublisherStore
from agents.research import (
    ChannelIntelligence,
    ResearchEngine,
    ResearchStore,
    Step2Pipeline,
)
from agents.scoring import ScoringEngine, ScoringStore
from agents.status import TESTING_MODE_WARNING, build_status
from agents.upload_watcher import UploadWatcher, VideoRegistry

CFG = ChannelManager().load("gagan_fan_club")
KEY = CFG["channel_key"]
PCT_TITLE = ("Class - 21 ||  Percentage By Gagan Pratap ||"
             "   Percentage By Gagan Pratap Playlist")
HCF_TITLE = ("Class - 12 || HCF and LCM By Gagan Pratap"
             " || HCF and LCM Playlist")


# ---------------------------------------------------------------------------
# Fakes (the Step 2/3 test fakes, verbatim behaviour)
# ---------------------------------------------------------------------------

_SUGGESTIONS = ["percentage", "percentage tricks", "percentage questions",
                "percentage one shot", "percentage in hindi",
                "maths class", "ssc maths", "railway maths",
                "bank exams", "gagan pratap maths"]


class FakeSuggestClient:
    """Deterministic autocomplete stand-in (records every query).

    Returns a fixed, realistic suggestion set — deliberately DIVERSE
    (like the live pool: exam keywords outrank long-tail topic
    phrases). A naive fake that suffixes every query produces a
    monotone 'percentage ...' pool whose generated description the
    Step 5 auditor correctly rejects for keyword stuffing."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def suggestions(self, query: str) -> list[str]:
        self.calls.append(query)
        q = query.strip().lower()
        out = [q] if q in _SUGGESTIONS else []
        out += [s for s in _SUGGESTIONS if s != q]
        return out[:10]


class FakeTagSource:
    def list_video_tags(self, video_ids: list[str]) -> dict[str, list[str]]:
        return {vid: ["percentage", "ssc maths", "railway maths",
                      "bank exams", "maths class", "percentage tricks",
                      "gagan pratap maths"] for vid in video_ids}


def make_competitor(video_id: str, views: int, published: str,
                    channel_id: str = "UC_RIVAL", title: str = None,
                    tags=None, likes=100, comments=10) -> CompetitorVideo:
    return CompetitorVideo(
        video_id=video_id, title=title or f"Video {video_id}",
        channel_id=channel_id, channel_title=f"Channel {channel_id}",
        published_at=published, description=f"desc {video_id}",
        view_count=views, like_count=likes, comment_count=comments,
        tags=tags)


class FakeCompetitorSource:
    """Deterministic search/videos stand-in (records every call)."""

    def __init__(self, cfg) -> None:
        self.quota_units = 0
        self.search_calls: list[str] = []
        self.details_calls: list[list[str]] = []
        own = cfg["channel_id"]
        self.details = {
            "COMP1": make_competitor(
                "COMP1", 100_000, "2026-11-21T00:00:00Z",
                title="Percentage Tricks for SSC CGL",
                tags=["percentage tricks", "percentage"]),
            "COMP3": make_competitor(
                "COMP3", 80_000, "2026-11-26T00:00:00Z", tags=[]),
            "COMP2": make_competitor(
                "COMP2", 50_000, "2026-11-01T00:00:00Z", tags=None),
            "OWN1": make_competitor(
                "OWN1", 999_999, "2026-11-01T00:00:00Z", channel_id=own),
            "NOISE1": make_competitor(
                "NOISE1", 500_000_000, "2026-11-01T00:00:00Z",
                title="My Percentage Morning Routine",
                tags=["vlog", "daily routine"]),
        }
        self.search_results = {
            "percentage": ["COMP1", "COMP2", "OWN1", "NOISE1"],
            "percentage ssc cgl": ["COMP3", "COMP1", "COMP2"],
        }

    def search_video_ids(self, query: str, max_results: int) -> list[str]:
        self.search_calls.append(query)
        self.quota_units += SEARCH_LIST_QUOTA_UNITS
        return list(self.search_results.get(query.strip().lower(), []))

    def get_video_details(self, video_ids: list[str]) -> list[CompetitorVideo]:
        self.details_calls.append(list(video_ids))
        self.quota_units += 1
        return [self.details[v] for v in video_ids if v in self.details]


class FakeTagStatsProvider:
    def __init__(self, counts):
        self.counts = counts
        self.calls = 0

    def tag_counts(self, video_ids):
        self.calls += 1
        return dict(self.counts)


class FakeStatsService:
    """Feedback statistics stand-in (counts calls, fixed numbers)."""

    def __init__(self, stats=None):
        self.stats = stats or {"view_count": 1000, "like_count": 10,
                               "comment_count": 2}
        self.calls: list[str] = []

    def get_video_stats(self, video_id: str):
        self.calls.append(video_id)
        return dict(self.stats)


# ---------------------------------------------------------------------------
# Wiring helpers
# ---------------------------------------------------------------------------

def make_video(video_id: str, title: str, privacy: str = "unlisted") -> dict:
    return {"video_id": video_id, "title": title,
            "privacy_status": privacy,
            "published_at": "2026-11-30T10:00:00Z"}


class Stack:
    """A full Step 2-5 stack over fakes on one temp DB."""

    def __init__(self, db: str, cfg=None):
        self.cfg = cfg or CFG
        self.registry = VideoRegistry(db)
        self.research_store = ResearchStore(db)
        self.competitor_store = CompetitorStore(db)
        self.scoring_store = ScoringStore(db)
        self.generator_store = GeneratorStore(db)
        intelligence = ChannelIntelligence(
            self.cfg, self.registry.list_videos(self.cfg["channel_key"]),
            tag_source=FakeTagSource())
        engine = ResearchEngine(self.cfg, FakeSuggestClient(), intelligence)
        self.step2 = Step2Pipeline(self.cfg, self.registry,
                                   self.research_store, engine)
        self.competitors = CompetitorEngine(
            self.cfg, self.competitor_store,
            FakeCompetitorSource(self.cfg))
        self.scoring = ScoringEngine(self.cfg, self.registry,
                                     self.research_store,
                                     self.competitor_store,
                                     self.scoring_store)
        self.step5 = Step5Pipeline(self.cfg, self.registry,
                                   self.research_store, self.scoring_store,
                                   self.competitor_store,
                                   self.generator_store)
        # Census counts must stay <= the registry's video count
        # (3 in these tests) — the real census is built from real
        # videos, so a count can never exceed the total there either.
        self.stats_provider = FakeTagStatsProvider(
            {"percentage": 3, "ssc maths": 3, "railway maths": 3,
             "bank exams": 2, "maths class": 2, "percentage tricks": 2,
             "gagan pratap maths": 1})

    def runner(self) -> PipelineRunner:
        return PipelineRunner(
            self.cfg, self.registry, self.step2, self.research_store,
            self.competitors, self.competitor_store, self.scoring,
            self.scoring_store, self.step5,
            stats_provider=self.stats_provider,
            existing_tags_fn=lambda _vid: ["percentage", "ssc cgl"])

    def close(self) -> None:
        for store in (self.generator_store, self.scoring_store,
                      self.competitor_store, self.research_store,
                      self.registry):
            store.close()


def seed_channel(registry: VideoRegistry) -> None:
    """Baseline catalogue (no jobs) incl. same-topic videos so the
    channel intelligence has something real to work with."""
    registry.register_baseline(KEY, [
        make_video("BASEPCT1", PCT_TITLE, privacy="public"),
        make_video("BASEPCT2", "Class - 20 || Percentage By Gagan Pratap",
                   privacy="public"),
    ])


def job_events(registry: VideoRegistry, video_id: str) -> list[str]:
    job = registry.get_job(KEY, video_id)
    rows = registry.conn.execute(
        "SELECT to_state FROM job_events WHERE job_id = ? ORDER BY id",
        (job["job_id"],))
    return [r["to_state"] for r in rows]


# ---------------------------------------------------------------------------
# Pipeline runner
# ---------------------------------------------------------------------------

class TestPipelineRunner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "test.db")
        # Seed the catalogue first: ChannelIntelligence captures the
        # registry's video list when the stack is built, exactly as a
        # fresh process would see it.
        registry = VideoRegistry(self.db)
        seed_channel(registry)
        registry.close()
        self.stack = Stack(self.db)
        self.runner = self.stack.runner()

    def tearDown(self) -> None:
        self.stack.close()
        self.tmp.cleanup()

    def _detected(self, video_id: str = "NEWVID1",
                  title: str = PCT_TITLE) -> dict:
        return self.stack.registry.register_new_video(
            KEY, make_video(video_id, title), origin="detected")

    def test_happy_path_walks_to_approval_pending(self) -> None:
        self._detected()
        summary = self.runner.run_cycle()
        self.assertEqual(summary["jobs_processed"], 1)
        result = summary["results"][0]
        self.assertEqual(result["outcome"], "approval_pending")
        self.assertEqual(result["steps"],
                         ["research", "competitors", "scoring", "generator"])
        job = self.stack.registry.get_job(KEY, "NEWVID1")
        self.assertEqual(job["state"], "APPROVAL_PENDING")
        # The full legal chain, in order, exactly once each.
        self.assertEqual(
            job_events(self.stack.registry, "NEWVID1"),
            ["DETECTED", "WAITING", "ANALYZING", "RESEARCHING",
             "SCORING", "GENERATING", "VALIDATING", "APPROVAL_PENDING"])
        # Mode 1 boundary: a pack exists, audit passed, NO approval
        # was recorded and nothing was applied by the runner.
        pack = self.stack.generator_store.get_pack(KEY, "NEWVID1")
        self.assertIsNotNone(pack)
        audit = self.stack.generator_store.latest_audit(KEY, "NEWVID1")
        self.assertEqual(audit["verdict"], "pass")
        # A second cycle is a clean no-op (job no longer eligible).
        self.assertEqual(self.runner.run_cycle()["jobs_processed"], 0)

    def test_needs_review_lands_failed_and_is_skipped(self) -> None:
        self._detected("NEWVID2", HCF_TITLE)
        summary = self.runner.run_cycle()
        result = summary["results"][0]
        self.assertEqual(result["outcome"], "needs_review")
        job = self.stack.registry.get_job(KEY, "NEWVID2")
        self.assertEqual(job["state"], "FAILED")
        self.assertTrue(job["error"].startswith("needs_review:"),
                        job["error"])
        # Later cycles never touch it again — not guessed past.
        self.assertEqual(self.runner.run_cycle()["jobs_processed"], 0)
        job = self.stack.registry.get_job(KEY, "NEWVID2")
        self.assertEqual(job["state"], "FAILED")

    def test_baseline_and_manual_jobs_are_never_picked_up(self) -> None:
        base = self.stack.registry.get_video_record(KEY, "BASEPCT1")
        self.stack.registry.ensure_job(KEY, base, origin="manual")
        self.stack.registry.register_new_video(
            KEY, make_video("MANUAL1", PCT_TITLE), origin="manual")
        self.assertEqual(self.runner.eligible_jobs(), [])
        self.assertEqual(self.runner.run_cycle()["jobs_processed"], 0)
        for vid in ("BASEPCT1", "MANUAL1"):
            self.assertEqual(
                self.stack.registry.get_job(KEY, vid)["state"], "DETECTED")
        with self.assertRaises(Step7Error):
            self.runner.run_job("BASEPCT1")

    def test_resume_from_researching(self) -> None:
        self._detected()
        # Walk Steps 2-3 by hand, as an earlier (crashed) run would
        # have left them, then let a FRESH runner finish the job.
        self.stack.step2.run("NEWVID1")
        self.stack.competitors.attach_to_job(
            self.stack.registry, self.stack.research_store, "NEWVID1")
        fresh = Stack(self.db)
        try:
            result = fresh.runner().run_job("NEWVID1")
        finally:
            fresh.close()
        self.assertEqual(result["outcome"], "approval_pending")
        self.assertEqual(result["from_state"], "RESEARCHING")
        self.assertEqual(result["steps"], ["scoring", "generator"])
        events = job_events(self.stack.registry, "NEWVID1")
        self.assertEqual(events.count("WAITING"), 1)
        self.assertEqual(events.count("RESEARCHING"), 1)
        self.assertEqual(events[-1], "APPROVAL_PENDING")

    def test_resume_from_analyzing_mid_chain(self) -> None:
        self._detected()
        registry = self.stack.registry
        registry.transition_job(KEY, "NEWVID1", "WAITING")
        registry.transition_job(KEY, "NEWVID1", "ANALYZING")
        result = self.runner.run_job("NEWVID1")
        self.assertEqual(result["outcome"], "approval_pending")
        self.assertEqual(
            job_events(registry, "NEWVID1"),
            ["DETECTED", "WAITING", "ANALYZING", "RESEARCHING",
             "SCORING", "GENERATING", "VALIDATING", "APPROVAL_PENDING"])

    def test_resume_from_scoring(self) -> None:
        self._detected()
        self.stack.step2.run("NEWVID1")
        self.stack.competitors.attach_to_job(
            self.stack.registry, self.stack.research_store, "NEWVID1")
        # The runner ensures the tag census before scoring; a manual
        # walk does the same, so the ranking the pack is built from
        # is the production one.
        self.stack.scoring.refresh_stats(self.stack.stats_provider)
        self.stack.scoring.score_job("NEWVID1")
        result = self.runner.run_job("NEWVID1")
        self.assertEqual(result["outcome"], "approval_pending")
        self.assertEqual(result["steps"], ["generator"])


# ---------------------------------------------------------------------------
# Feedback loop
# ---------------------------------------------------------------------------

APPLIED_AT = "2026-12-01T11:27:07+00:00"


def at(text: str) -> datetime:
    return datetime.fromisoformat(text)


class TestFeedback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "test.db")
        self.registry = VideoRegistry(self.db)
        self.pub_store = PublisherStore(self.db)  # creates Step 6 tables
        self.store = FeedbackStore(self.db)
        self.collector = FeedbackCollector(CFG, self.registry, self.store)
        # A VERIFIED job whose apply Step 6 verified at APPLIED_AT.
        self.registry.register_new_video(
            KEY, make_video("VERIFIED1", PCT_TITLE), origin="detected")
        for state in ("WAITING", "ANALYZING", "RESEARCHING", "SCORING",
                      "GENERATING", "VALIDATING", "APPROVAL_PENDING",
                      "APPLYING", "VERIFIED"):
            self.registry.transition_job(KEY, "VERIFIED1", state)
        self.registry.conn.execute(
            "INSERT INTO publish_runs (job_id, pack_id, channel_key,"
            " video_id, action, status, detail, created_at)"
            " VALUES (1, 1, ?, 'VERIFIED1', 'apply', 'verified', NULL, ?)",
            (KEY, APPLIED_AT))
        self.registry.conn.commit()
        # A non-verified job must never appear in the schedule.
        self.registry.register_new_video(
            KEY, make_video("PENDING1", PCT_TITLE), origin="detected")

    def tearDown(self) -> None:
        self.store.close()
        self.pub_store.close()
        self.registry.close()
        self.tmp.cleanup()

    def _due_offsets(self, now: str) -> list[int]:
        return [d["offset_days"] for d in self.collector.due(at(now))]

    def test_due_schedule_anchored_to_apply_time(self) -> None:
        self.assertEqual(self._due_offsets("2026-12-01T11:27:06+00:00"), [])
        self.assertEqual(self._due_offsets("2026-12-01T12:00:00+00:00"), [0])
        self.assertEqual(self._due_offsets("2026-12-08T11:27:07+00:00"),
                         [0, 7])
        self.assertEqual(self._due_offsets("2026-12-15T11:27:07+00:00"),
                         [0, 7, 14])
        self.assertEqual(self._due_offsets("2026-12-31T11:27:07+00:00"),
                         [0, 7, 14, 30])
        # The non-verified job contributes nothing, ever.
        due = self.collector.due(at("2027-06-01T00:00:00+00:00"))
        self.assertTrue(all(d["video_id"] == "VERIFIED1" for d in due))

    def test_collect_stores_snapshot_and_clears_due(self) -> None:
        service = FakeStatsService()
        summary = self.collector.collect_due(
            service, now=at("2026-12-01T12:00:00+00:00"))
        self.assertEqual(len(summary["collected"]), 1)
        row = summary["collected"][0]
        self.assertEqual(row["offset_days"], 0)
        self.assertEqual(row["scheduled_for"], APPLIED_AT)
        self.assertEqual(row["view_count"], 1000)
        self.assertEqual(row["like_count"], 10)
        self.assertEqual(row["comment_count"], 2)
        self.assertEqual(self._due_offsets("2026-12-01T12:00:00+00:00"), [])
        # +7d arrives later and collects independently.
        summary = self.collector.collect_due(
            service, now=at("2026-12-09T00:00:00+00:00"))
        self.assertEqual([r["offset_days"] for r in summary["collected"]],
                         [7])
        rows = self.store.list_snapshots(KEY, "VERIFIED1")
        self.assertEqual([r["offset_days"] for r in rows], [0, 7])
        self.assertEqual(service.calls, ["VERIFIED1", "VERIFIED1"])


# ---------------------------------------------------------------------------
# Multi-channel readiness + status report
# ---------------------------------------------------------------------------

class TestMultiChannelAndStatus(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_dummy_second_channel_by_config_alone(self) -> None:
        channels_dir = self.root / "config" / "channels"
        channels_dir.mkdir(parents=True)
        dummy = json.loads(json.dumps(CFG))
        dummy.pop("_paths", None)
        dummy.update({
            "channel_key": "dummy_channel",
            "channel_name": "Dummy Channel",
            "channel_id": "TO_BE_CONFIRMED",
            "database_file": "database/dummy.db",
            "oauth": {"client_secrets_file": "config/client_secrets.json",
                      "token_file": "config/tokens/dummy_token.json",
                      "scopes": list(CFG["oauth"]["scopes"])},
        })
        (channels_dir / "dummy_channel.json").write_text(
            json.dumps(dummy, indent=2), encoding="utf-8")

        cm = ChannelManager(channels_dir=channels_dir, project_root=self.root)
        cfg = cm.load("dummy_channel")
        self.assertEqual(cfg["channel_key"], "dummy_channel")
        self.assertTrue(cfg["_paths"]["database_file"].startswith(
            str(self.root)))
        self.assertFalse(ChannelManager.channel_id_confirmed(cfg))

        # Watcher + the full runner stack instantiate per-channel
        # with zero code changes (faked transports, temp DB).
        db = cfg["_paths"]["database_file"]
        stack = Stack(db, cfg=cfg)
        try:
            class FakeService:
                def get_my_channel(self):
                    return {"channel_id": "UC_DUMMY",
                            "uploads_playlist_id": "UU_DUMMY"}

                def list_uploads_page(self, playlist_id, page_token=None):
                    return {"videos": [], "next_page_token": None}

            watcher = UploadWatcher(cfg, stack.registry, FakeService())
            self.assertEqual(watcher.poll_once()["baseline"], True)
            runner = stack.runner()
            self.assertEqual(runner.channel_key, "dummy_channel")
            self.assertEqual(runner.eligible_jobs(), [])
        finally:
            stack.close()
        # …and the real channel config is untouched by any of this.
        self.assertEqual(ChannelManager().load(KEY)["channel_id"],
                         CFG["channel_id"])

    def test_status_report_fields(self) -> None:
        db = str(self.root / "status.db")
        registry = VideoRegistry(db)
        try:
            registry.register_baseline(KEY, [
                make_video("BASE1", PCT_TITLE, privacy="public"),
                make_video("BASE2", PCT_TITLE, privacy="public"),
                make_video("BASE3", PCT_TITLE, privacy="public"),
            ])
            registry.baseline_done(KEY)  # creates the channel_state row
            registry.mark_baseline_done(KEY, CFG["channel_id"])
            registry.register_new_video(
                KEY, make_video("JOBDET", PCT_TITLE), origin="detected")
            registry.register_new_video(
                KEY, make_video("JOBPEND", PCT_TITLE), origin="manual")
            for state in ("WAITING", "ANALYZING", "RESEARCHING", "SCORING",
                          "GENERATING", "VALIDATING", "APPROVAL_PENDING"):
                registry.transition_job(KEY, "JOBPEND", state)
        finally:
            registry.close()

        status = build_status(ChannelManager(), KEY, db_override=db)
        self.assertEqual(status["baseline"]["known_videos"], 5)
        self.assertTrue(status["baseline"]["baseline_done"])
        self.assertEqual(status["jobs"]["total"], 2)
        self.assertEqual(status["jobs"]["by_state"],
                         {"APPROVAL_PENDING": 1, "DETECTED": 1})
        self.assertEqual(len(status["approvals_pending"]), 1)
        pending = status["approvals_pending"][0]
        self.assertEqual(pending["video_id"], "JOBPEND")
        self.assertIn("awaiting Boss", pending["approval"])
        self.assertIn("youtube.force-ssl",
                      " ".join(status["token"]["config_scopes"]))
        self.assertIn("Testing mode", status["oauth_warning"])
        self.assertIn("2026-12-08", TESTING_MODE_WARNING)
        self.assertEqual(status["feedback"]["due_now"], 0)


if __name__ == "__main__":
    unittest.main()
