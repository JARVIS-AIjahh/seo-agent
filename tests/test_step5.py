"""Step 5 unit tests — no credentials, no network.

Covers (DESIGN-CHATGPT-v2.md §1.6, §1.7, §6 Step 5 verification):
  * Generator limits: a pack NEVER exceeds 500 tag chars by
    YouTube's real counting (space-containing tags are quoted,
    +2 each — not just the comma-joined length), 100 title chars
    or 5000 description bytes, however big the pool / boilerplate.
  * Tag selection quality: highest VIRAL-SCORE first, the topic tag
    always included, very-weak keywords never proposed, the budget
    filled close to the limit, legacy tags only filling the rest.
  * Title: the channel's 'Class - N || <Chapter> By <Teacher>'
    identity is preserved; hooks come from the scored pool.
  * Traceability: every generated tag traces to the scored pool or
    the video's existing tags.
  * Auditor acceptance behaviour: a clean pack passes; DELIBERATELY
    INJECTED faults are each caught with a specific finding —
    over-limit tag set, competitor channel name as a tag, an
    off-topic high-score keyword, an invented tag, a duplicate tag,
    an over-long title, an over-long description, a stuffed
    description.
  * Pipeline: SCORING -> GENERATING -> VALIDATING -> APPROVAL_PENDING
    on a passing audit (persisted pack + verdict); a failing audit
    blocks the job in VALIDATING.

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
from agents.competitors import CompetitorStore, CompetitorVideo
from agents.generator import (
    PackAuditor,
    AuditContext,
    SeoGenerator,
    SeoPack,
    Step5Pipeline,
    GeneratorStore,
    _relevance_context,
    build_description,
    build_title,
    effective_tag_chars,
    joined_tag_chars,
    select_tags,
)
from agents.research import Candidate, Evidence, ResearchStore
from agents.scoring import KeywordScore, ScoringStore, band_for
from agents.topic_detector import detect_topic
from agents.upload_watcher import VideoRegistry

CFG = ChannelManager().load("gagan_fan_club")
TOPIC = "Percentage"
PCT_TITLE = ("Class - 21 || Percentage By Gagan Pratap ||"
             " Percentage By Gagan Pratap Playlist")
EXISTING_TAGS = ["percentage", "gagan pratap", "ssc cgl"]


def make_score(keyword: str, vs: float, conf: float = 90.0) -> KeywordScore:
    return KeywordScore(
        keyword=keyword, keyword_norm=keyword.lower(), demand=vs,
        competition_weakness=vs, relevance=80.0, competitor_evidence=vs,
        channel_fit=vs, viral_score=vs, band=band_for(vs),
        confidence=conf, evidence_summary={"fixture": True})


def fixture_scores(extra: list[KeywordScore] | None = None) -> list[KeywordScore]:
    scores = [
        make_score("ssc maths", 59.78, 91.8),
        make_score("railway maths", 58.96, 91.8),
        make_score("percentage", 53.23, 99.1),
        make_score("maths class", 50.97, 91.8),
        make_score("percentage tricks", 44.14, 95.0),
        make_score("percentage formula", 23.41, 11.8),  # very weak
    ]
    return scores + list(extra or [])


def score_rows(scores: list[KeywordScore]) -> list[dict]:
    return [s.to_dict() for s in scores]


# ---------------------------------------------------------------------------
# Generator — pure functions
# ---------------------------------------------------------------------------

class TestGeneratorLimits(unittest.TestCase):
    def test_tag_packing_never_exceeds_and_fills_close(self):
        scores = [make_score(f"percentage practice set {i:02d}",
                             90.0 - i * 0.5) for i in range(80)]
        tags, detail = select_tags(score_rows(scores), [], TOPIC, 500)
        joined = len(",".join(tags))
        self.assertLessEqual(joined, 500)
        self.assertGreater(joined, 400)  # filled close to the limit
        self.assertEqual(detail["tag_chars"], joined)
        # Priority: the highest-scored keyword is in, order is VS order.
        self.assertEqual(tags[0], "percentage practice set 00")

    def test_tag_packing_respects_youtube_effective_count(self):
        # Regression for the Step 6 live failure: YouTube wraps any
        # tag containing a space in quotes (+2 chars), so the real
        # count is higher than the comma-joined length. Pack #1
        # passed the old audit at joined=500 but was effective=552
        # and the API rejected it (HTTP 400, invalid keywords).
        scores = [make_score(f"percentage practice set {i:02d}",
                             90.0 - i * 0.5) for i in range(80)]
        tags, detail = select_tags(score_rows(scores), [], TOPIC, 500)
        effective = effective_tag_chars(tags)
        self.assertLessEqual(effective, 500)
        self.assertGreater(effective, 400)  # still fills close
        self.assertEqual(detail["tag_chars_effective"], effective)
        self.assertEqual(detail["tag_chars"], joined_tag_chars(tags))
        # With all-spaced tags the two counts must actually differ —
        # otherwise this test is not exercising the quote overhead.
        self.assertGreater(effective, joined_tag_chars(tags))

    def test_tag_selection_prefers_higher_vs_under_tight_budget(self):
        scores = score_rows([make_score("low scorer tag", 30.0),
                             make_score("high scorer tag", 90.0)])
        tags, _ = select_tags(scores, [], TOPIC, 20)
        self.assertEqual(tags, ["high scorer tag"])

    def test_very_weak_never_proposed_even_with_budget_left(self):
        tags, detail = select_tags(score_rows(fixture_scores()),
                                   EXISTING_TAGS, TOPIC, 500)
        self.assertNotIn("percentage formula", tags)
        self.assertGreaterEqual(detail["skipped_very_weak"], 1)
        # ...while everything moderate-or-better from the pool is in.
        for expected in ("percentage", "ssc maths", "railway maths",
                         "maths class", "percentage tricks"):
            self.assertIn(expected, tags)

    def test_topic_tag_always_included(self):
        # Even when the topic keyword is not the pool's top scorer.
        tags, _ = select_tags(score_rows(fixture_scores()), [], TOPIC, 500)
        self.assertEqual(tags[0], "percentage")

    def test_existing_tags_only_fill_and_dedupe(self):
        tags, detail = select_tags(score_rows(fixture_scores()),
                                   EXISTING_TAGS, TOPIC, 500)
        self.assertIn("gagan pratap", tags)       # legacy tag filled in
        self.assertEqual(tags.count("percentage"), 1)  # never duplicated
        self.assertEqual(detail["from_existing"], 2)   # gagan pratap, ssc cgl

    def test_floor_relevance_pool_tags_skipped_with_context(self):
        # The live finding: 'xat' (a vidIQ-list leftover in the
        # channel's historical tags) and '4k' reached mid VIRAL-SCOREs
        # on demand/fit signals while sharing no vocabulary with the
        # topic. With a relevance context the generator never proposes
        # them; without one (pure packing) it still would.
        scores = score_rows([make_score("xat", 66.0), make_score("4k", 60.0),
                             make_score("percentage", 53.0)])
        rel_ctx = _relevance_context(TOPIC, CFG, "Gagan Pratap")
        tags, detail = select_tags(scores, [], TOPIC, 500, rel_ctx=rel_ctx)
        self.assertEqual(tags, ["percentage"])
        self.assertEqual(detail["skipped_irrelevant"], 2)
        unscreened, _ = select_tags(scores, [], TOPIC, 500)
        self.assertIn("xat", unscreened)

    def test_malformed_pool_tags_skipped(self):
        scores = score_rows([make_score("bad,tag", 99.0),
                             make_score("x" * 150, 98.0),
                             make_score("good tag", 50.0)])
        tags, _ = select_tags(scores, [], TOPIC, 500)
        self.assertEqual(tags, ["good tag"])

    def test_title_preserves_channel_format(self):
        topic_row = detect_topic(PCT_TITLE, CFG).to_dict()
        title = build_title(PCT_TITLE, topic_row, TOPIC,
                            score_rows(fixture_scores()), CFG)
        self.assertTrue(
            title.startswith("Class - 21 || Percentage By Gagan Pratap"))
        self.assertLessEqual(len(title), 100)
        self.assertIn("SSC Maths", title)  # top hook replaced the dupe segment
        self.assertNotIn("Playlist", title)

    def test_title_falls_back_to_traditional_segment(self):
        topic_row = detect_topic(PCT_TITLE, CFG).to_dict()
        weak = score_rows([make_score("percentage", 53.0)])
        title = build_title(PCT_TITLE, topic_row, TOPIC, weak, CFG)
        self.assertEqual(
            title,
            "Class - 21 || Percentage By Gagan Pratap ||"
            " Percentage By Gagan Pratap Playlist")

    def test_description_within_bytes_even_with_huge_boilerplate(self):
        cfg = copy.deepcopy(CFG)
        cfg["seo"]["description_boilerplate"] = "boilerplate " * 1000
        topic_row = detect_topic(PCT_TITLE, CFG).to_dict()
        desc = build_description(topic_row, TOPIC,
                                 score_rows(fixture_scores()),
                                 ["percentage"], cfg)
        self.assertLessEqual(len(desc.encode("utf-8")), 5000)
        self.assertIn("percentage", desc.lower())


# ---------------------------------------------------------------------------
# Auditor — clean pass + injected faults
# ---------------------------------------------------------------------------

class AuditorFixture(unittest.TestCase):
    def setUp(self):
        self.topic_row = detect_topic(PCT_TITLE, CFG).to_dict()
        self.scores = score_rows(fixture_scores())
        self.video = {"video_id": "VID1", "title": PCT_TITLE}
        generator = SeoGenerator(CFG)
        self.pack, _ = generator.generate(
            self.video, self.topic_row, TOPIC, self.scores, EXISTING_TAGS)
        self.ctx = AuditContext(
            topic=TOPIC, cfg=CFG,
            pool_norms={s["keyword_norm"] for s in self.scores},
            existing_norms={"percentage", "gagan pratap", "ssc cgl"},
            competitor_names={"dear sir", "rakesh yadav"},
            teacher="Gagan Pratap")
        self.auditor = PackAuditor()

    def audit(self, pack: SeoPack):
        return self.auditor.audit(pack, self.ctx)

    def mutated(self, **changes) -> SeoPack:
        data = {"title": self.pack.title,
                "description": self.pack.description,
                "tags": list(self.pack.tags)}
        data.update(changes)
        return SeoPack(**data)


class TestAuditorCleanPass(AuditorFixture):
    def test_generated_pack_passes(self):
        result = self.audit(self.pack)
        self.assertTrue(result.passed, result.to_dict())
        self.assertEqual(result.findings, [])

    def test_generated_pack_limits(self):
        self.assertLessEqual(self.pack.tag_chars, 500)
        self.assertLessEqual(self.pack.title_chars, 100)
        self.assertLessEqual(self.pack.description_bytes, 5000)

    def test_pack_traceability(self):
        allowed = self.ctx.pool_norms | self.ctx.existing_norms
        for tag in self.pack.tags:
            self.assertIn(tag.lower(), allowed)


class TestAuditorInjections(AuditorFixture):
    def test_injected_over_limit_tag_set_caught(self):
        # Traceable pool keywords, padded far past the 500 budget.
        extra = [f"percentage practice set {i:02d}" for i in range(40)]
        ctx = AuditContext(
            topic=TOPIC, cfg=CFG,
            pool_norms=self.ctx.pool_norms | set(extra),
            existing_norms=self.ctx.existing_norms,
            competitor_names=self.ctx.competitor_names,
            teacher="Gagan Pratap")
        pack = self.mutated(tags=list(self.pack.tags) + extra)
        self.assertGreater(pack.tag_chars, 500)
        result = self.auditor.audit(pack, ctx)
        self.assertFalse(result.passed)
        self.assertIn("tags_too_long", result.codes())

    def test_joined_under_limit_but_effective_over_caught(self):
        # Regression for the Step 6 live failure (pack #1: joined
        # exactly 500, effective 552 -> YouTube HTTP 400). A tag set
        # whose comma-joined length is WITHIN 500 but whose real
        # YouTube count (space-containing tags quoted, +2 each)
        # exceeds 500 must FAIL the audit with tags_too_long.
        spaced = [f"percentage practice set {i:02d}" for i in range(18)]
        self.assertLessEqual(joined_tag_chars(spaced), 500)   # 485
        self.assertGreater(effective_tag_chars(spaced), 500)  # 521
        ctx = AuditContext(
            topic=TOPIC, cfg=CFG,
            pool_norms=self.ctx.pool_norms | set(spaced),
            existing_norms=self.ctx.existing_norms,
            competitor_names=self.ctx.competitor_names,
            teacher="Gagan Pratap")
        pack = self.mutated(tags=spaced)
        self.assertLessEqual(pack.tag_chars, 500)
        self.assertGreater(pack.tag_chars_effective, 500)
        result = self.auditor.audit(pack, ctx)
        self.assertFalse(result.passed)
        self.assertIn("tags_too_long", result.codes())
        # The finding records BOTH counts.
        finding = next(f for f in result.findings
                       if f.code == "tags_too_long")
        self.assertIn(str(effective_tag_chars(spaced)), finding.message)
        self.assertIn(str(joined_tag_chars(spaced)), finding.message)

    def test_injected_off_topic_high_score_keyword_caught(self):
        # An off-topic keyword that (wrongly) scored at the top of
        # the pool: it IS traceable to the pool, so traceability must
        # stay silent — relevance is the specific catch.
        ctx = AuditContext(
            topic=TOPIC, cfg=CFG,
            pool_norms=self.ctx.pool_norms | {"cooking recipes"},
            existing_norms=self.ctx.existing_norms,
            competitor_names=self.ctx.competitor_names,
            teacher="Gagan Pratap")
        pack = self.mutated(tags=list(self.pack.tags) + ["cooking recipes"])
        result = self.auditor.audit(pack, ctx)
        self.assertFalse(result.passed)
        self.assertIn("irrelevant_tag", result.codes())
        self.assertNotIn("invented_tag", result.codes())

    def test_injected_competitor_channel_tag_caught(self):
        pack = self.mutated(tags=list(self.pack.tags) + ["dear sir"])
        result = self.audit(pack)
        self.assertFalse(result.passed)
        self.assertIn("competitor_channel_tag", result.codes())

    def test_injected_invented_tag_caught(self):
        pack = self.mutated(tags=list(self.pack.tags)
                            + ["totally invented keyword"])
        result = self.audit(pack)
        self.assertFalse(result.passed)
        self.assertIn("invented_tag", result.codes())

    def test_injected_duplicate_tag_caught(self):
        pack = self.mutated(tags=list(self.pack.tags)
                            + [self.pack.tags[0]])
        result = self.audit(pack)
        self.assertFalse(result.passed)
        self.assertIn("duplicate_tag", result.codes())

    def test_injected_long_title_caught(self):
        pack = self.mutated(title="Percentage " + "x" * 120)
        result = self.audit(pack)
        self.assertFalse(result.passed)
        self.assertIn("title_too_long", result.codes())

    def test_injected_long_description_caught(self):
        pack = self.mutated(description="percentage " + "pad " * 2000)
        result = self.audit(pack)
        self.assertFalse(result.passed)
        self.assertIn("description_too_long", result.codes())

    def test_injected_stuffed_description_caught(self):
        pack = self.mutated(
            description="percentage tricks " * 15 + "percentage")
        result = self.audit(pack)
        self.assertFalse(result.passed)
        self.assertIn("description_stuffing", result.codes())

    def test_injected_missing_topic_caught(self):
        pack = SeoPack(title="Maths Class || SSC Maths",
                       description="A class about maths in hindi.",
                       tags=["ssc maths", "maths class"])
        result = self.audit(pack)
        self.assertFalse(result.passed)
        self.assertIn("keyword_missing_title", result.codes())
        self.assertIn("keyword_missing_tags", result.codes())


# ---------------------------------------------------------------------------
# Pipeline — states, persistence, the audit gate
# ---------------------------------------------------------------------------

class TestPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "test.db")
        self.registry = VideoRegistry(self.db)
        self.research = ResearchStore(self.db)
        self.scoring = ScoringStore(self.db)
        self.competitors = CompetitorStore(self.db)
        self.store = GeneratorStore(self.db)
        self.pipeline = Step5Pipeline(CFG, self.registry, self.research,
                                      self.scoring, self.competitors,
                                      self.store)
        self.video = {"video_id": "VID1", "title": PCT_TITLE,
                      "privacy_status": "unlisted",
                      "published_at": "2026-11-30T00:00:00Z"}
        self.registry.register_new_video(CFG["channel_key"], self.video,
                                         origin="detected")
        for state in ("WAITING", "ANALYZING", "RESEARCHING", "SCORING"):
            self.registry.transition_job(CFG["channel_key"], "VID1", state)
        self.job = self.registry.get_job(CFG["channel_key"], "VID1")
        result = detect_topic(PCT_TITLE, CFG)
        self.research.save_topic(self.job, result)
        self.research.replace_candidates(self.job, TOPIC, [
            Candidate(keyword="percentage", keyword_norm="percentage",
                      evidence=[Evidence(source="channel_tags",
                                         raw="percentage",
                                         detail={"frequency": 26})])])
        # A Step 3 competitor whose channel name is a banned tag.
        ranked = [CompetitorVideo(
            video_id="COMP1", title="Percentage Tricks for SSC CGL",
            channel_id="UC_RIVAL", channel_title="Maths Concept King",
            published_at="2026-11-21T00:00:00Z", view_count=100000,
            like_count=10, comment_count=2,
            tags=["percentage"], views_per_day=10000.0)]
        self.competitors.save_harvest(CFG["channel_key"], TOPIC,
                                      ["Percentage"], ranked, 0)
        self.competitors.link_job(self.job, TOPIC,
                                  self.competitors.list_topic_videos(
                                      CFG["channel_key"], TOPIC))

    def tearDown(self):
        self.store.close()
        self.competitors.close()
        self.scoring.close()
        self.research.close()
        self.registry.close()
        self.tmp.cleanup()

    def _seed_scores(self, extra=None):
        job = self.registry.get_job(CFG["channel_key"], "VID1")
        self.scoring.replace_scores(job, TOPIC, fixture_scores(extra))

    def test_passing_pipeline_reaches_approval_pending(self):
        self._seed_scores()
        summary = self.pipeline.run("VID1", existing_tags=EXISTING_TAGS)
        self.assertEqual(summary["audit"]["verdict"], "pass")
        self.assertEqual(summary["pack_status"], "audit_passed")
        job = self.registry.get_job(CFG["channel_key"], "VID1")
        self.assertEqual(job["state"], "APPROVAL_PENDING")
        # Pack + verdict persisted.
        pack = self.store.get_pack(CFG["channel_key"], "VID1")
        self.assertEqual(pack["status"], "audit_passed")
        self.assertLessEqual(pack["tag_chars"], 500)
        audit = self.store.latest_audit(CFG["channel_key"], "VID1")
        self.assertEqual(audit["verdict"], "pass")
        # The legal chain was walked, in order.
        events = [r["to_state"] for r in self.registry.conn.execute(
            "SELECT to_state FROM job_events WHERE job_id = ? ORDER BY id",
            (self.job["job_id"],))]
        chain = [s for s in events
                 if s in ("GENERATING", "VALIDATING", "APPROVAL_PENDING")]
        self.assertEqual(chain, ["GENERATING", "VALIDATING",
                                 "APPROVAL_PENDING"])

    def test_competitor_name_keyword_is_caught_and_blocks(self):
        # A keyword can be topical AND high-scored yet still be a
        # competitor's channel name ('maths concept king' shares the
        # 'maths' vocabulary, so it passes the relevance screen and
        # the generator proposes it). The AUDITOR's competitor check
        # must catch it and block approval.
        self._seed_scores(extra=[make_score("maths concept king", 95.0, 90.0)])
        summary = self.pipeline.run("VID1", existing_tags=EXISTING_TAGS)
        self.assertIn("maths concept king", summary["pack"]["tags"])
        self.assertEqual(summary["audit"]["verdict"], "fail")
        self.assertIn("competitor_channel_tag",
                      [f["code"] for f in summary["audit"]["findings"]])
        job = self.registry.get_job(CFG["channel_key"], "VID1")
        self.assertEqual(job["state"], "VALIDATING")  # blocked, not approved
        pack = self.store.get_pack(CFG["channel_key"], "VID1")
        self.assertEqual(pack["status"], "audit_failed")

    def test_run_refuses_wrong_state(self):
        self.registry.register_new_video(
            CFG["channel_key"],
            {"video_id": "VID2", "title": PCT_TITLE,
             "privacy_status": "unlisted", "published_at": None},
            origin="detected")
        with self.assertRaises(Exception):
            self.pipeline.run("VID2", existing_tags=[])

    def test_run_refuses_unscored_job(self):
        with self.assertRaises(Exception):
            self.pipeline.run("VID1", existing_tags=EXISTING_TAGS)


if __name__ == "__main__":
    unittest.main()
