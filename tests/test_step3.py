"""Step 3 unit tests — no credentials, no network.

Covers (DESIGN-CHATGPT-v2.md §6, Step 3 verification + §8 honesty):
  * Harvest: competitor videos for a topic are found via faked
    search.list + videos.list responses; per-video evidence (title,
    channel, publish date, views, likes, comments) is recorded.
  * Velocity: views/day computed from view count and publish date
    (age floored at 1 day; missing inputs -> None, never invented).
  * No fabricated tags: a video whose API response carries no tags is
    stored with tags NULL / tags_available False; a video with tags
    stores exactly what the API returned.
  * Own-channel videos are excluded (channel intelligence != rivals).
  * Quota cache: a second harvest for the same topic makes NO new
    search calls and reports quota_units = 0; --refresh re-searches.
  * Pipeline wiring: evidence links to a RESEARCHING job and the job's
    state does not move; jobs in other states are refused.

Run:  ./venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.channel_manager import ChannelManager
from agents.competitors import (
    SEARCH_LIST_QUOTA_UNITS,
    CompetitorEngine,
    CompetitorStore,
    CompetitorVideo,
    Step3Error,
    build_search_queries,
    compute_views_per_day,
)
from agents.research import ResearchStore
from agents.topic_detector import detect_topic
from agents.upload_watcher import VideoRegistry

NOW = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
PCT_TITLE = ("Class - 21 ||  Percentage By Gagan Pratap ||"
             "   Percentage By Gagan Pratap Playlist")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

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
            # 100k views, 10 days old -> 10,000/day; tags returned.
            # Found by the BARE query only: qualifies via title/tags
            # (topic 'percentage' + niche signal 'ssc').
            "COMP1": make_competitor(
                "COMP1", 100_000, "2026-11-21T00:00:00Z",
                title="Percentage Tricks for SSC CGL",
                tags=["percentage tricks", "percentage"]),
            # 80k views, 5 days old -> 16,000/day; empty tag list returned.
            # Found by the niche query -> topical by provenance.
            "COMP3": make_competitor(
                "COMP3", 80_000, "2026-11-26T00:00:00Z", tags=[]),
            # 50k views, 30 days old -> 1,666.67/day; NO tags returned.
            # Also returned by the niche query -> topical by provenance.
            "COMP2": make_competitor(
                "COMP2", 50_000, "2026-11-01T00:00:00Z", tags=None),
            # the channel's OWN video — must never appear as a competitor
            "OWN1": make_competitor(
                "OWN1", 999_999, "2026-11-01T00:00:00Z", channel_id=own),
            # global-viral noise: topic word but NO niche signal, bare
            # query only — must be filtered out despite 500M views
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
        self.quota_units += 1  # one videos.list call in these tests
        return [self.details[v] for v in video_ids if v in self.details]


# ---------------------------------------------------------------------------
# Velocity + query construction
# ---------------------------------------------------------------------------

class TestVelocityAndQueries(unittest.TestCase):
    def test_views_per_day(self) -> None:
        self.assertEqual(
            compute_views_per_day(1000, "2026-11-21T00:00:00Z", NOW), 100.0)

    def test_views_per_day_age_floor_one_day(self) -> None:
        # published 12 hours ago -> age floored to 1 day, not 0.5
        self.assertEqual(
            compute_views_per_day(500, "2026-11-30T12:00:00Z", NOW), 500.0)

    def test_views_per_day_missing_inputs(self) -> None:
        self.assertIsNone(compute_views_per_day(None, "2026-11-21T00:00:00Z", NOW))
        self.assertIsNone(compute_views_per_day(100, None, NOW))
        self.assertIsNone(compute_views_per_day(100, "not-a-date", NOW))

    def test_search_queries_from_config(self) -> None:
        cfg = ChannelManager().load("gagan_fan_club")
        self.assertEqual(build_search_queries("Percentage", cfg),
                         ["Percentage", "Percentage ssc cgl"])


# ---------------------------------------------------------------------------
# Harvest + cache
# ---------------------------------------------------------------------------

class TestHarvest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "viral_seo.db"
        self.store = CompetitorStore(self.db)
        self.cfg = ChannelManager().load("gagan_fan_club")
        self.source = FakeCompetitorSource(self.cfg)
        self.engine = CompetitorEngine(self.cfg, self.store, self.source)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_harvest_records_evidence_ranked_by_views(self) -> None:
        result = self.engine.harvest("Percentage", now=NOW)
        self.assertFalse(result.from_cache)
        ids = [c["video_id"] for c in result.competitors]
        self.assertEqual(ids, ["COMP1", "COMP3", "COMP2"])  # views desc
        top = result.competitors[0]
        self.assertEqual(top["rank"], 1)
        self.assertEqual(top["view_count"], 100_000)
        self.assertEqual(top["views_per_day"], 10_000.0)
        self.assertEqual(top["like_count"], 100)
        self.assertEqual(top["comment_count"], 10)
        self.assertEqual(top["channel_title"], "Channel UC_RIVAL")
        self.assertEqual(top["published_at"], "2026-11-21T00:00:00Z")
        # quota: 2 search calls (100 each) + 1 videos.list call
        self.assertEqual(result.quota_units, 2 * SEARCH_LIST_QUOTA_UNITS + 1)

    def test_own_channel_videos_excluded(self) -> None:
        result = self.engine.harvest("Percentage", now=NOW)
        ids = [c["video_id"] for c in result.competitors]
        self.assertNotIn("OWN1", ids)

    def test_global_viral_noise_filtered_out(self) -> None:
        # NOISE1 has 500M views and the topic word in its title, but no
        # niche signal and no niche-query provenance -> not a competitor.
        result = self.engine.harvest("Percentage", now=NOW)
        ids = [c["video_id"] for c in result.competitors]
        self.assertNotIn("NOISE1", ids)
        self.assertEqual(ids[0], "COMP1")  # real competitor ranks first

    def test_no_fabricated_tags(self) -> None:
        self.engine.harvest("Percentage", now=NOW)
        stored = {c["video_id"]: c
                  for c in self.store.list_topic_videos(
                      "gagan_fan_club", "Percentage")}
        # API returned tags -> stored exactly as returned
        self.assertEqual(stored["COMP1"]["tags"],
                         ["percentage tricks", "percentage"])
        self.assertTrue(stored["COMP1"]["tags_available"])
        # API returned an empty list -> available, empty
        self.assertEqual(stored["COMP3"]["tags"], [])
        self.assertTrue(stored["COMP3"]["tags_available"])
        # API returned NO tags -> NULL + unavailable, never invented
        self.assertIsNone(stored["COMP2"]["tags"])
        self.assertFalse(stored["COMP2"]["tags_available"])

    def test_second_harvest_uses_cache_no_new_search(self) -> None:
        first = self.engine.harvest("Percentage", now=NOW)
        self.assertFalse(first.from_cache)
        calls_after_first = list(self.source.search_calls)
        self.assertEqual(len(calls_after_first), 2)
        second = self.engine.harvest("Percentage", now=NOW)
        self.assertTrue(second.from_cache)
        self.assertEqual(second.quota_units, 0)
        # THE quota assertion: no new search (or details) calls at all
        self.assertEqual(self.source.search_calls, calls_after_first)
        self.assertEqual(len(self.source.details_calls), 1)
        self.assertEqual([c["video_id"] for c in second.competitors],
                         [c["video_id"] for c in first.competitors])

    def test_refresh_bypasses_cache(self) -> None:
        self.engine.harvest("Percentage", now=NOW)
        again = self.engine.harvest("Percentage", now=NOW, refresh=True)
        self.assertFalse(again.from_cache)
        self.assertEqual(len(self.source.search_calls), 4)

    def test_top_n_capped_at_20(self) -> None:
        for i in range(25):
            vid = f"BULK{i:02d}"
            self.source.details[vid] = make_competitor(
                vid, 1000 + i, "2026-11-01T00:00:00Z",
                title=f"Percentage tricks class {i}", tags=["ssc maths"])
            self.source.search_results["percentage"].append(vid)
        result = self.engine.harvest("Percentage", now=NOW)
        self.assertEqual(len(result.competitors), 20)
        # highest views overall still ranks first
        self.assertEqual(result.competitors[0]["video_id"], "COMP1")


# ---------------------------------------------------------------------------
# Pipeline wiring (evidence attaches in RESEARCHING; state never moves)
# ---------------------------------------------------------------------------

class TestJobAttachment(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "viral_seo.db"
        self.registry = VideoRegistry(self.db)
        self.topics = ResearchStore(self.db)
        self.store = CompetitorStore(self.db)
        self.cfg = ChannelManager().load("gagan_fan_club")
        self.source = FakeCompetitorSource(self.cfg)
        self.engine = CompetitorEngine(self.cfg, self.store, self.source)

    def tearDown(self) -> None:
        self.store.close()
        self.topics.close()
        self.registry.close()
        self.tmp.cleanup()

    def _job_in_state(self, video_id: str, target: str) -> dict:
        video = {"video_id": video_id, "title": PCT_TITLE,
                 "privacy_status": "public",
                 "published_at": "2026-11-30T10:00:00Z"}
        job = self.registry.register_new_video(
            "gagan_fan_club", video, origin="manual")
        chain = ["WAITING", "ANALYZING", "RESEARCHING", "SCORING"]
        for state in chain:
            if job["state"] == target:
                break
            job = self.registry.transition_job(
                "gagan_fan_club", video_id, state)
        result = detect_topic(PCT_TITLE, self.cfg)
        self.topics.save_topic(job, result)
        return job

    def test_attach_links_evidence_and_state_stays_researching(self) -> None:
        self._job_in_state("VIDS3", "RESEARCHING")
        summary = self.engine.attach_to_job(
            self.registry, self.topics, "VIDS3", now=NOW)
        self.assertEqual(summary["topic"], "Percentage")
        self.assertEqual(summary["competitors_linked"], 3)
        self.assertEqual(summary["job_state"], "RESEARCHING")
        job = self.registry.get_job("gagan_fan_club", "VIDS3")
        self.assertEqual(job["state"], "RESEARCHING")  # Step 3 moves nothing
        evidence = self.store.list_job_evidence("gagan_fan_club", "VIDS3")
        self.assertEqual([e["video_id"] for e in evidence],
                         ["COMP1", "COMP3", "COMP2"])

    def test_attach_topic_jobs_links_all_researching_jobs(self) -> None:
        self._job_in_state("VIDT1", "RESEARCHING")
        self._job_in_state("VIDT2", "RESEARCHING")
        summary = self.engine.attach_topic_jobs(
            self.registry, "Percentage", now=NOW)
        self.assertEqual(sorted(summary["jobs_linked"]), ["VIDT1", "VIDT2"])
        # one harvest served both jobs (cache/quota discipline)
        self.assertEqual(len(self.source.search_calls), 2)

    def test_attach_refuses_job_not_in_researching(self) -> None:
        self._job_in_state("VIDS4", "DETECTED")
        with self.assertRaises(Step3Error):
            self.engine.attach_to_job(
                self.registry, self.topics, "VIDS4", now=NOW)

    def test_attach_refuses_unknown_video(self) -> None:
        with self.assertRaises(Step3Error):
            self.engine.attach_to_job(
                self.registry, self.topics, "NO_SUCH_VIDEO", now=NOW)


if __name__ == "__main__":
    unittest.main(verbosity=2)
