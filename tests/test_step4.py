"""Step 4 unit tests — no credentials, no network.

Covers (DESIGN-CHATGPT-v2.md §2, §6 Step 4 verification):
  * Determinism: identical signals -> identical score, every time.
  * Component bounds: every component and VS stays within 0-100.
  * Band mapping: the design's six bands at their boundaries.
  * Calibration ordering on fixture evidence mirroring the real
    Percentage evidence pattern: 'maths class' (broad channel-wide
    demand, no incumbents) > 'percentage' (root of the suggestion
    tree, brutal incumbents) > 'percentage tricks' (suggestion
    presence, one incumbent) > 'percentage formula' (no demand
    evidence -> gated weakness, very weak band).
  * Missing-evidence honesty: a keyword with zero evidence scores
    low with zero confidence — never mid/high; "no incumbents" is
    gated when there is no demand evidence at all.
  * Pipeline: a RESEARCHING job moves to SCORING and its pool is
    persisted; jobs in other states are refused; the calibration
    path scores an absent keyword without pool membership.

Run:  ./venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.channel_manager import ChannelManager
from agents.competitors import CompetitorStore, CompetitorVideo
from agents.research import Candidate, Evidence, ResearchStore
from agents.scoring import (
    KeywordSignals,
    ScoreContext,
    ScoringEngine,
    ScoringStore,
    Step4Error,
    band_for,
    score_keyword,
)
from agents.topic_detector import detect_topic
from agents.upload_watcher import VideoRegistry

CFG = ChannelManager().load("gagan_fan_club")
TOPIC = "Percentage"
PCT_TITLE = ("Class - 21 || Percentage By Gagan Pratap ||"
             " Percentage By Gagan Pratap Playlist")


def pct_context(**overrides) -> ScoreContext:
    base = dict(topic=TOPIC, cfg=CFG, pool_prefix_max=188,
                pool_max_freq=26, competitor_count=20,
                tag_available_count=17, field_max_velocity=39268.0)
    base.update(overrides)
    return ScoreContext(**base)


def calibration_signals() -> dict[str, KeywordSignals]:
    """Fixture signals mirroring the real stored Percentage evidence
    (Step 2 pool + Step 3 competitors + tag census pattern)."""
    return {
        # vidIQ 82 — tagged on ~all of the channel's videos, used by
        # 25/27 same-topic videos, zero competitor incumbents.
        "maths class": KeywordSignals(
            keyword="maths class", keyword_norm="maths class",
            channel_tags_freq=25, cw_tagged=220, cw_total=227),
        # vidIQ 71 — root of the suggestion tree (prefix max), the
        # channel's most-used topic tag, 12 title incumbents at high
        # velocity + 6 exact-tag users among competitors.
        "percentage": KeywordSignals(
            keyword="percentage", keyword_norm="percentage",
            prefix_count=187, channel_tags_freq=26,
            cw_tagged=27, cw_total=227,
            title_velocities=[13000.0] * 12, tag_match_count=6),
        # vidIQ 62 — exact suggestion at rank 0, same-topic tag staple,
        # one title incumbent (5,280/day) + one tag-only user.
        "percentage tricks": KeywordSignals(
            keyword="percentage tricks", keyword_norm="percentage tricks",
            ac_rows=1, ac_seeds=1, ac_best_rank=0, prefix_count=10,
            channel_tags_freq=26, cw_tagged=27, cw_total=227,
            title_velocities=[5280.0], tag_only_velocities=[3903.0],
            tag_match_count=2),
        # vidIQ 24 — absent from the pool; a single competitor tag.
        "percentage formula": KeywordSignals(
            keyword="percentage formula", keyword_norm="percentage formula",
            tag_only_velocities=[5280.0], tag_match_count=1),
    }


class TestBands(unittest.TestCase):
    def test_band_boundaries(self):
        self.assertEqual(band_for(100), "exceptional")
        self.assertEqual(band_for(85), "exceptional")
        self.assertEqual(band_for(84.99), "high")
        self.assertEqual(band_for(70), "high")
        self.assertEqual(band_for(55), "good")
        self.assertEqual(band_for(40), "moderate")
        self.assertEqual(band_for(25), "weak")
        self.assertEqual(band_for(24.99), "very weak")
        self.assertEqual(band_for(0), "very weak")


class TestScoringMath(unittest.TestCase):
    def test_determinism(self):
        sig = calibration_signals()["percentage tricks"]
        first = score_keyword(sig, pct_context())
        for _ in range(5):
            again = score_keyword(sig, pct_context())
            self.assertEqual(first.to_dict(), again.to_dict())

    def test_component_bounds(self):
        ctx = pct_context()
        for sig in calibration_signals().values():
            score = score_keyword(sig, ctx)
            for value in (score.demand, score.competition_weakness,
                          score.relevance, score.competitor_evidence,
                          score.channel_fit, score.viral_score,
                          score.confidence):
                self.assertGreaterEqual(value, 0.0)
                self.assertLessEqual(value, 100.0)

    def test_calibration_ordering(self):
        """DESIGN §2 acceptance: reproduce the vidIQ ORDERING."""
        ctx = pct_context()
        scores = {name: score_keyword(sig, ctx)
                  for name, sig in calibration_signals().items()}
        self.assertGreater(scores["maths class"].viral_score,
                           scores["percentage"].viral_score)
        self.assertGreater(scores["percentage"].viral_score,
                           scores["percentage tricks"].viral_score)
        self.assertGreater(scores["percentage tricks"].viral_score,
                           scores["percentage formula"].viral_score)
        self.assertEqual(scores["percentage formula"].band, "very weak")

    def test_zero_evidence_is_low_and_unconfident(self):
        sig = KeywordSignals(keyword="cooking recipes",
                             keyword_norm="cooking recipes")
        score = score_keyword(sig, pct_context())
        self.assertLess(score.viral_score, 25.0)
        self.assertEqual(score.band, "very weak")
        self.assertEqual(score.confidence, 0.0)
        self.assertEqual(score.demand, 0.0)
        self.assertEqual(score.competitor_evidence, 0.0)

    def test_zero_evidence_topic_keyword_still_low(self):
        # Contains the topic (relevance 80) but NO evidence anywhere:
        # weakness is gated, so it cannot climb out of very weak.
        sig = KeywordSignals(keyword="percentage formula",
                             keyword_norm="percentage formula")
        score = score_keyword(sig, pct_context())
        self.assertLess(score.viral_score, 25.0)
        self.assertEqual(score.confidence, 0.0)
        self.assertLessEqual(score.competition_weakness, 15.0)

    def test_weakness_gate_needs_demand_evidence(self):
        # Same "no incumbents" as 'maths class', but with demand
        # evidence the gate lifts and weakness is genuinely high.
        gated = score_keyword(
            KeywordSignals(keyword="x", keyword_norm="x"), pct_context())
        proven = score_keyword(
            KeywordSignals(keyword="x", keyword_norm="x",
                           cw_tagged=200, cw_total=227), pct_context())
        self.assertLessEqual(gated.competition_weakness, 15.0)
        self.assertEqual(proven.competition_weakness, 100.0)

    def test_brutal_incumbents_crush_weakness(self):
        sig = calibration_signals()["percentage"]
        score = score_keyword(sig, pct_context())
        self.assertLess(score.competition_weakness, 1.0)
        self.assertGreater(score.demand, 40.0)  # demand survives


# ---------------------------------------------------------------------------
# Pipeline + calibration path (temp DB, faked census provider)
# ---------------------------------------------------------------------------

class FakeTagStatsProvider:
    def __init__(self, counts):
        self.counts = counts
        self.calls = 0

    def tag_counts(self, video_ids):
        self.calls += 1
        return dict(self.counts)


class TestPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "test.db")
        self.registry = VideoRegistry(self.db)
        self.research = ResearchStore(self.db)
        self.competitors = CompetitorStore(self.db)
        self.store = ScoringStore(self.db)
        self.engine = ScoringEngine(CFG, self.registry, self.research,
                                    self.competitors, self.store)
        # One video + job walked to RESEARCHING with a stored pool.
        self.video = {"video_id": "VID1", "title": PCT_TITLE,
                      "privacy_status": "unlisted",
                      "published_at": "2026-11-30T00:00:00Z"}
        self.registry.register_new_video(CFG["channel_key"], self.video,
                                         origin="detected")
        for state in ("WAITING", "ANALYZING", "RESEARCHING"):
            self.registry.transition_job(CFG["channel_key"], "VID1", state)
        job = self.registry.get_job(CFG["channel_key"], "VID1")
        result = detect_topic(PCT_TITLE, CFG)
        self.research.save_topic(job, result)
        candidates = [
            Candidate(keyword="percentage", keyword_norm="percentage",
                      evidence=[Evidence(
                          source="channel_tags", raw="percentage",
                          detail={"frequency": 26,
                                  "example_video_ids": ["VID1"]}),
                          Evidence(source="related_search", raw="percentage",
                                   seed="percentage tricks",
                                   detail={"rank": 0,
                                           "via_seed": "percentage"})]),
            Candidate(keyword="maths class", keyword_norm="maths class",
                      evidence=[Evidence(
                          source="channel_tags", raw="maths class",
                          detail={"frequency": 25,
                                  "example_video_ids": ["VID1"]})]),
        ]
        self.research.replace_candidates(job, TOPIC, candidates)
        # One linked competitor targeting 'percentage' in its title.
        ranked = [CompetitorVideo(
            video_id="COMP1", title="Percentage Tricks for SSC CGL",
            channel_id="UC_RIVAL", channel_title="Rival",
            published_at="2026-11-21T00:00:00Z", view_count=100000,
            like_count=10, comment_count=2,
            tags=["percentage"], views_per_day=10000.0)]
        self.competitors.save_harvest(CFG["channel_key"], TOPIC,
                                      ["Percentage"], ranked, 0)
        self.competitors.link_job(job, TOPIC,
                                  self.competitors.list_topic_videos(
                                      CFG["channel_key"], TOPIC))
        # Census snapshot via the provider path: this registry holds a
        # single video and both tags sit on it (counts stay consistent
        # with the census total by construction).
        provider = FakeTagStatsProvider({"maths class": 1, "percentage": 1})
        summary = self.engine.refresh_stats(provider)
        self.assertEqual(summary["total_videos"], 1)
        self.assertEqual(provider.calls, 1)

    def tearDown(self):
        self.store.close()
        self.competitors.close()
        self.research.close()
        self.registry.close()
        self.tmp.cleanup()

    def test_score_job_moves_to_scoring_and_persists(self):
        summary = self.engine.score_job("VID1")
        job = self.registry.get_job(CFG["channel_key"], "VID1")
        self.assertEqual(job["state"], "SCORING")
        self.assertEqual(summary["scored"], 2)
        stored = self.store.list_scores(CFG["channel_key"], "VID1")
        self.assertEqual(len(stored), 2)
        self.assertTrue(all(0.0 <= s["viral_score"] <= 100.0
                            for s in stored))
        # Re-scoring a SCORING job refreshes in place (idempotent).
        self.engine.score_job("VID1")
        self.assertEqual(
            len(self.store.list_scores(CFG["channel_key"], "VID1")), 2)

    def test_score_job_refuses_wrong_state(self):
        self.registry.register_new_video(
            CFG["channel_key"],
            {"video_id": "VID2", "title": PCT_TITLE,
             "privacy_status": "unlisted", "published_at": None},
            origin="detected")
        with self.assertRaises(Step4Error):
            self.engine.score_job("VID2")

    def test_calibration_path_scores_absent_keyword(self):
        result = self.engine.score_arbitrary(TOPIC, "percentage formula",
                                             video_id="VID1")
        self.assertFalse(result["in_pool"])
        self.assertEqual(result["score"]["band"], "very weak")
        self.assertEqual(result["score"]["confidence"], 0.0)
        rows = self.store.list_calibration(CFG["channel_key"], TOPIC)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["keyword_norm"], "percentage formula")

    def test_calibration_path_reuses_pool_evidence(self):
        result = self.engine.score_arbitrary(TOPIC, "percentage",
                                             video_id="VID1")
        self.assertTrue(result["in_pool"])
        self.assertGreater(result["score"]["confidence"], 50.0)


if __name__ == "__main__":
    unittest.main()
