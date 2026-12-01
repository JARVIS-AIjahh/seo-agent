"""Step 2 unit tests — no credentials, no network.

Covers (DESIGN-CHATGPT-v2.md §6, Step 2 verification):
  * Topic detection: clear match from the channel's title format;
    ambiguous titles (two config topics) flagged needs-review, never
    guessed; unmatched titles flagged needs-review with the title-format
    chapter phrase recorded as a suggestion only; word-boundary matching
    ('Ratio' inside 'Operations' is not a match); human override.
  * Research foundation: candidates gathered from faked autocomplete /
    related / channel sources — every candidate carries evidence
    (source + raw), duplicates merge their evidence, pool reaches the
    >= 30 target for a Percentage topic.
  * Pipeline + state machine: DETECTED -> WAITING -> ANALYZING ->
    RESEARCHING with the transitions logged in order; a needs-review
    job lands in FAILED with a 'needs_review:' error and an override
    requeues it; a job already past RESEARCHING is refused.

Run:  ./venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.channel_manager import ChannelManager
from agents.research import (
    ChannelIntelligence,
    ResearchEngine,
    ResearchStore,
    Step2Error,
    Step2Pipeline,
)
from agents.topic_detector import detect_topic
from agents.upload_watcher import VideoRegistry

PCT_TITLE = ("Class - 21 ||  Percentage By Gagan Pratap ||"
             "   Percentage By Gagan Pratap Playlist")
GEO_TITLE = "Class - 26 || Geometry By Gagan Pratap || Geometry Playlist"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeSuggestClient:
    """Deterministic autocomplete stand-in (records every query)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def suggestions(self, query: str) -> list[str]:
        self.calls.append(query)
        q = query.strip().lower()
        return [q, f"{q} tricks", f"{q} in hindi", f"{q} questions",
                f"{q} one shot", "maths class", "ssc maths",
                "percentage", "percentage tricks"]


class FakeTagSource:
    def list_video_tags(self, video_ids: list[str]) -> dict[str, list[str]]:
        return {vid: ["percentage", "percentage tricks", "maths class",
                      "gagan pratap maths"] for vid in video_ids}


def make_video(video_id: str, title: str) -> dict:
    return {"video_id": video_id, "title": title,
            "privacy_status": "public", "published_at": "2026-11-30T10:00:00Z"}


def channel_videos() -> list[dict]:
    return [make_video("VIDPCT1", PCT_TITLE),
            make_video("VIDPCT2",
                       "Class - 20 || Percentage By Gagan Pratap"),
            make_video("VIDGEO1", GEO_TITLE)]


def make_engine(cfg) -> ResearchEngine:
    intelligence = ChannelIntelligence(cfg, channel_videos(),
                                       tag_source=FakeTagSource())
    return ResearchEngine(cfg, FakeSuggestClient(), intelligence)


# ---------------------------------------------------------------------------
# Topic detection
# ---------------------------------------------------------------------------

class TestTopicDetection(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = ChannelManager().load("gagan_fan_club")

    def test_clear_match_from_title_format(self) -> None:
        result = detect_topic(PCT_TITLE, self.cfg)
        self.assertEqual(result.status, "detected")
        self.assertEqual(result.topic, "Percentage")
        self.assertFalse(result.needs_review)
        self.assertEqual(result.title_format.class_number, 21)
        self.assertEqual(result.title_format.chapter_phrase, "Percentage")
        self.assertEqual(result.title_format.teacher, "Gagan Pratap")

    def test_ambiguous_title_needs_review_not_guessed(self) -> None:
        result = detect_topic(
            "Class - 3 || Percentage and Geometry By Gagan Pratap", self.cfg)
        self.assertEqual(result.status, "ambiguous")
        self.assertIsNone(result.topic)
        self.assertTrue(result.needs_review)
        self.assertEqual(set(result.matched_topics),
                         {"Percentage", "Geometry"})

    def test_no_match_records_chapter_suggestion_only(self) -> None:
        # 'HCF and LCM' is a real chapter on other channels but is NOT in
        # this channel's config topic list, so it stays a suggestion.
        result = detect_topic(
            "Class - 12 || HCF and LCM By Gagan Pratap"
            " || HCF and LCM Playlist", self.cfg)
        self.assertEqual(result.status, "no_match")
        self.assertIsNone(result.topic)
        self.assertTrue(result.needs_review)
        # the chapter phrase is evidence/suggestion — never the topic
        self.assertEqual(result.title_format.chapter_phrase, "HCF and LCM")
        self.assertIn("HCF and LCM", result.reason)

    def test_number_system_detected(self) -> None:
        # Regression (Step 3 config fix): chapters harvested from the
        # channel's own baselined titles were added to topic_keywords.
        result = detect_topic(
            "Class - 5 || Number System By Gagan Pratap"
            " || Number System By Gagan Pratap Playlist", self.cfg)
        self.assertEqual(result.status, "detected")
        self.assertEqual(result.topic, "Number System")
        self.assertFalse(result.needs_review)

    def test_calculation_and_simplification_detected(self) -> None:
        result = detect_topic(
            "Class - 12 || Calculation and Simplification By Gagan Pratap"
            " || Simplification Playlist", self.cfg)
        self.assertEqual(result.status, "detected")
        self.assertEqual(result.topic, "Calculation and Simplification")

    def test_longer_phrase_wins_over_contained_topic(self) -> None:
        # 'Geometry' is contained in 'Coordinate Geometry' and 'Ratio'
        # in 'Ratio and Proportion' — the longer phrase must win, so
        # these are single-topic detections, not ambiguous.
        result = detect_topic(
            "Class - 1 || Coordinate Geometry By Gagan Pratap", self.cfg)
        self.assertEqual(result.status, "detected")
        self.assertEqual(result.topic, "Coordinate Geometry")
        result = detect_topic(
            "Class - 4 || Ratio and Proportion By Gagan Pratap", self.cfg)
        self.assertEqual(result.status, "detected")
        self.assertEqual(result.topic, "Ratio and Proportion")

    def test_no_match_plain_title(self) -> None:
        result = detect_topic("My daily vlog ep 4", self.cfg)
        self.assertEqual(result.status, "no_match")
        self.assertIsNone(result.title_format.chapter_phrase)
        self.assertIsNone(result.title_format.class_number)

    def test_word_boundary_no_false_match(self) -> None:
        # 'ratio' inside 'Operations' must NOT match the Ratio topic.
        result = detect_topic(
            "Class - 1 || Operations By Gagan Pratap", self.cfg)
        self.assertEqual(result.status, "no_match")
        self.assertEqual(result.matched_topics, [])

    def test_human_override(self) -> None:
        result = detect_topic("totally unrelated title", self.cfg,
                              override="Percentage")
        self.assertEqual(result.status, "override")
        self.assertEqual(result.topic, "Percentage")
        self.assertFalse(result.needs_review)


# ---------------------------------------------------------------------------
# Candidate gathering
# ---------------------------------------------------------------------------

class TestResearchGathering(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = ChannelManager().load("gagan_fan_club")
        self.engine = make_engine(self.cfg)
        self.candidates = self.engine.gather("Percentage")

    def test_pool_reaches_target_size(self) -> None:
        self.assertGreaterEqual(len(self.candidates), 30)

    def test_every_candidate_has_evidence(self) -> None:
        for cand in self.candidates:
            self.assertTrue(cand.evidence, cand.keyword)
            for ev in cand.evidence:
                self.assertTrue(ev.source)
                self.assertTrue(ev.raw)

    def test_duplicates_merge_evidence_across_sources(self) -> None:
        by_norm = {c.keyword_norm: c for c in self.candidates}
        merged = by_norm["percentage tricks"]
        sources = {ev.source for ev in merged.evidence}
        self.assertIn("youtube_autocomplete", sources)
        self.assertIn("channel_tags", sources)
        # norms are unique — the pool really deduped
        self.assertEqual(len(by_norm), len(self.candidates))

    def test_teacher_seed_was_queried(self) -> None:
        suggest = self.engine.suggest
        self.assertIn("percentage by gagan pratap", suggest.calls)

    def test_no_class_labels_or_empty_keywords(self) -> None:
        for cand in self.candidates:
            self.assertTrue(cand.keyword_norm)
            self.assertNotRegex(cand.keyword_norm, r"^class\s*-\s*\d+$")


# ---------------------------------------------------------------------------
# Pipeline + state machine
# ---------------------------------------------------------------------------

class TestStep2Pipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "viral_seo.db"
        self.registry = VideoRegistry(self.db)
        self.store = ResearchStore(self.db)
        self.cfg = ChannelManager().load("gagan_fan_club")
        self.pipeline = Step2Pipeline(self.cfg, self.registry, self.store,
                                      make_engine(self.cfg))

    def tearDown(self) -> None:
        self.store.close()
        self.registry.close()
        self.tmp.cleanup()

    def _register(self, video_id: str, title: str) -> None:
        self.registry.register_new_video(
            "gagan_fan_club", make_video(video_id, title), origin="manual")

    def _event_states(self, video_id: str) -> list[str]:
        job = self.registry.get_job("gagan_fan_club", video_id)
        rows = self.registry.conn.execute(
            "SELECT to_state FROM job_events WHERE job_id = ? ORDER BY id",
            (job["job_id"],)).fetchall()
        return [r["to_state"] for r in rows]

    def test_happy_path_states_and_persistence(self) -> None:
        self._register("VIDP1", PCT_TITLE)
        summary = self.pipeline.run("VIDP1")
        self.assertEqual(summary["outcome"], "researched")
        self.assertEqual(summary["job_state"], "RESEARCHING")
        self.assertGreaterEqual(summary["candidate_count"], 30)
        job = self.registry.get_job("gagan_fan_club", "VIDP1")
        self.assertEqual(job["state"], "RESEARCHING")
        # transitions happened one legal step at a time, in order
        self.assertEqual(self._event_states("VIDP1"),
                         ["DETECTED", "WAITING", "ANALYZING", "RESEARCHING"])
        topic = self.store.get_topic("gagan_fan_club", "VIDP1")
        self.assertEqual(topic["status"], "detected")
        self.assertEqual(topic["topic"], "Percentage")
        self.assertEqual(topic["class_number"], 21)
        stored = self.store.list_candidates("gagan_fan_club", "VIDP1")
        self.assertGreaterEqual(len(stored), 30)
        self.assertTrue(all(c["evidence_count"] >= 1 for c in stored))

    def test_needs_review_fails_job_then_override_rescues(self) -> None:
        self._register("VIDA1",
                       "Class - 3 || Percentage and Geometry By Gagan Pratap")
        summary = self.pipeline.run("VIDA1")
        self.assertEqual(summary["outcome"], "needs_review")
        job = self.registry.get_job("gagan_fan_club", "VIDA1")
        self.assertEqual(job["state"], "FAILED")
        self.assertTrue(job["error"].startswith("needs_review:"))
        topic = self.store.get_topic("gagan_fan_club", "VIDA1")
        self.assertEqual(topic["status"], "ambiguous")
        self.assertTrue(topic["needs_review"])
        # re-run without an override stays failed; with one it requeues
        summary2 = self.pipeline.run("VIDA1")
        self.assertEqual(summary2["outcome"], "failed")
        summary3 = self.pipeline.run("VIDA1", topic_override="Percentage")
        self.assertEqual(summary3["outcome"], "researched")
        job = self.registry.get_job("gagan_fan_club", "VIDA1")
        self.assertEqual(job["state"], "RESEARCHING")

    def test_unknown_video_rejected(self) -> None:
        with self.assertRaises(Step2Error):
            self.pipeline.run("NO_SUCH_VIDEO")

    def test_job_past_step2_refused(self) -> None:
        self._register("VIDP2", PCT_TITLE)
        self.pipeline.run("VIDP2")
        for state in ("SCORING", "GENERATING"):
            self.registry.transition_job("gagan_fan_club", "VIDP2", state)
        with self.assertRaises(Step2Error):
            self.pipeline.run("VIDP2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
