"""Pipeline Runner — end-to-end automation up to APPROVAL_PENDING.

Part of BUILD STEP 7 (see DESIGN-CHATGPT-v2.md §1.3, §4 Mode 1,
§6 Step 7).

This module chains the step modules that already exist — it adds no
new SEO logic of its own:

    Step 2  agents.research     DETECTED -> ... -> RESEARCHING
    Step 3  agents.competitors  competitor evidence attaches (no move)
    Step 4  agents.scoring      RESEARCHING -> SCORING
    Step 5  agents.generator    SCORING -> ... -> APPROVAL_PENDING

**Mode 1 (supervised) boundary:** the runner stops at
APPROVAL_PENDING. Applying a pack still requires Boss's recorded
approval plus the Step 6 publisher (agents.publisher) — the runner
never approves and never applies, and nothing in this module writes
to YouTube metadata or touches visibility.

**Which jobs are automatic:** only jobs for videos the Upload
Watcher itself detected (``videos.origin = 'detected'`` — genuinely
new uploads). Jobs created by hand for baseline/manual videos are
explicit-instruction work (DESIGN §1.2: the back catalogue is never
retro-processed unless told to) and are driven through the step CLIs
by a human, never by this runner — not even with ``--run``.

**Resumability (Safety Rule 1):** every stage is entered from the
job's *persisted* state, so a job left mid-pipeline by a crash is
continued from exactly that state on the next cycle; state
transitions stay guarded by the Step 1 state machine, so a crash can
never corrupt a job's state. A topic that needs review lands the job
in FAILED with its ``needs_review:`` reason (Step 2 does this) and
the runner skips it forever after — it is never guessed past. Any
other stage error also lands the job in FAILED with the reason
recorded, where a human can requeue it (FAILED -> DETECTED) after a
fix.

The long-lived ``--loop`` mode is what the ``seo-agent-pipeline``
systemd service runs; each cycle also collects any due Step 7
feedback snapshots (agents.feedback — collection only).

CLI:
  python -m agents.pipeline --once [--channel KEY]
  python -m agents.pipeline --loop [--channel KEY]
  python -m agents.pipeline --run VIDEO_ID [--channel KEY]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

try:  # package import (python -m agents.pipeline)
    from .channel_manager import ChannelManager, ConfigError
    from .competitors import (
        CompetitorEngine,
        CompetitorStore,
        RequestsCompetitorClient,
        Step3Error,
    )
    from .feedback import FeedbackCollector, FeedbackStore, RequestsStatsClient
    from .generator import GeneratorStore, Step5Error, Step5Pipeline
    from .research import (
        ResearchStore,
        Step2Error,
        Step2Pipeline,
        build_engine as build_research_engine,
    )
    from .research import RequestsTagClient
    from .scoring import (
        RequestsTagStatsProvider,
        ScoringEngine,
        ScoringStore,
        Step4Error,
    )
    from .upload_watcher import (
        AuthRequiredError,
        AuthSetupError,
        StateTransitionError,
        VideoRegistry,
        build_credentials,
    )
except ImportError:  # direct script execution
    from channel_manager import ChannelManager, ConfigError  # type: ignore
    from competitors import (  # type: ignore
        CompetitorEngine,
        CompetitorStore,
        RequestsCompetitorClient,
        Step3Error,
    )
    from feedback import FeedbackCollector, FeedbackStore, RequestsStatsClient  # type: ignore
    from generator import GeneratorStore, Step5Error, Step5Pipeline  # type: ignore
    from research import (  # type: ignore
        ResearchStore,
        Step2Error,
        Step2Pipeline,
        build_engine as build_research_engine,
    )
    from research import RequestsTagClient  # type: ignore
    from scoring import (  # type: ignore
        RequestsTagStatsProvider,
        ScoringEngine,
        ScoringStore,
        Step4Error,
    )
    from upload_watcher import (  # type: ignore
        AuthRequiredError,
        AuthSetupError,
        StateTransitionError,
        VideoRegistry,
        build_credentials,
    )


class Step7Error(RuntimeError):
    """A pipeline action cannot proceed."""


#: Only watcher-detected uploads are processed automatically. Any other
#: origin ('baseline', 'manual') is explicit-instruction work.
AUTO_ORIGIN = "detected"

#: States the runner will pick up. FAILED needs a human; APPROVAL_PENDING
#: waits for Boss (Mode 1); APPLYING/VERIFIED belong to Step 6.
AUTO_STATES = ("DETECTED", "WAITING", "ANALYZING", "RESEARCHING",
               "SCORING", "GENERATING", "VALIDATING")

_STAGE_ERRORS = (Step2Error, Step3Error, Step4Error, Step5Error,
                 StateTransitionError, RuntimeError)


class PipelineRunner:
    """Chains Steps 2-5 for eligible jobs, one job at a time."""

    def __init__(self, cfg: dict[str, Any], registry: VideoRegistry,
                 step2: Step2Pipeline, research_store: ResearchStore,
                 competitors: CompetitorEngine,
                 competitor_store: CompetitorStore,
                 scoring: ScoringEngine, scoring_store: ScoringStore,
                 step5: Step5Pipeline,
                 stats_provider: Any = None,
                 existing_tags_fn: Optional[Callable[[str], list[str]]] = None
                 ) -> None:
        self.cfg = cfg
        self.channel_key = cfg["channel_key"]
        self.registry = registry
        self.step2 = step2
        self.research_store = research_store
        self.competitors = competitors
        self.competitor_store = competitor_store
        self.scoring = scoring
        self.scoring_store = scoring_store
        self.step5 = step5
        self.stats_provider = stats_provider
        self.existing_tags_fn = existing_tags_fn or (lambda _vid: [])

    # -- eligibility ---------------------------------------------------------
    def _video_origin(self, video_id: str) -> Optional[str]:
        video = self.registry.get_video_record(self.channel_key, video_id)
        return video.get("origin") if video else None

    def eligible_jobs(self) -> list[dict[str, Any]]:
        """Jobs the runner may process automatically right now:
        watcher-detected origin and a mid-pipeline state."""
        placeholders = ",".join("?" for _ in AUTO_STATES)
        rows = self.registry.conn.execute(
            "SELECT j.* FROM jobs j JOIN videos v"
            " ON v.channel_key = j.channel_key AND v.video_id = j.video_id"
            " WHERE j.channel_key = ? AND v.origin = ?"
            f" AND j.state IN ({placeholders}) ORDER BY j.job_id",
            (self.channel_key, AUTO_ORIGIN, *AUTO_STATES))
        return [dict(r) for r in rows]

    # -- helpers ---------------------------------------------------------------
    def _fail_job(self, video_id: str, reason: str) -> None:
        """Land a job in FAILED with the reason (never from a state
        owned by Step 6 / Boss)."""
        job = self.registry.get_job(self.channel_key, video_id)
        if job is None or job["state"] in ("FAILED", "APPROVAL_PENDING",
                                           "APPLYING", "VERIFIED"):
            return
        try:
            self.registry.transition_job(
                self.channel_key, video_id, "FAILED",
                note="step7 pipeline: stage error", error=reason)
        except StateTransitionError:
            pass  # state moved under us; the recorded report still stands

    def _ensure_stats(self) -> None:
        """Best-effort: build the Step 4 tag census once if missing.
        Scoring is defined without it (census signals read as 0), so a
        failure here never blocks the pipeline."""
        try:
            if self.stats_provider is not None and \
                    self.scoring_store.stats_meta(self.channel_key) is None:
                self.scoring.refresh_stats(self.stats_provider)
        except Exception:
            pass

    # -- one job ---------------------------------------------------------------
    def run_job(self, video_id: str) -> dict[str, Any]:
        """Advance one eligible job as far as APPROVAL_PENDING.

        Returns a per-job report dict; stage failures are reported,
        not raised, and land the job in FAILED with the reason.
        """
        job = self.registry.get_job(self.channel_key, video_id)
        if job is None:
            raise Step7Error(
                f"no job for video {video_id} on channel {self.channel_key}")
        origin = self._video_origin(video_id)
        if origin != AUTO_ORIGIN:
            raise Step7Error(
                f"video {video_id} has origin {origin!r} — the pipeline "
                f"runner only processes watcher-detected uploads "
                f"(origin {AUTO_ORIGIN!r}); manual/baseline videos are "
                "driven through the step CLIs on explicit instruction")
        state = job["state"]
        if state not in AUTO_STATES:
            return {"video_id": video_id, "outcome": "not_eligible",
                    "job_state": state, "steps": []}

        report: dict[str, Any] = {"video_id": video_id,
                                  "from_state": state, "steps": []}
        try:
            # --- Steps 2+3: research + competitor evidence -------------
            if state in ("DETECTED", "WAITING", "ANALYZING") or (
                    state == "RESEARCHING" and not
                    self.research_store.list_candidates(self.channel_key,
                                                        video_id)):
                summary = self.step2.run(video_id)
                report["step2"] = {k: summary.get(k) for k in
                                   ("outcome", "topic_name",
                                    "candidate_count")}
                if summary["outcome"] == "needs_review":
                    # For a fresh job Step 2 has already landed it in
                    # FAILED with the needs_review reason — skip it,
                    # never guess. (Report the persisted state as-is.)
                    job = self.registry.get_job(self.channel_key, video_id)
                    report.update({"outcome": "needs_review",
                                   "job_state": job["state"] if job else None,
                                   "error": summary.get("topic") and
                                   summary["topic"].get("reason")})
                    return report
                if summary["outcome"] != "researched":
                    report.update({"outcome": summary["outcome"],
                                   "job_state": "FAILED"})
                    return report
                report["steps"].append("research")
                state = "RESEARCHING"

            if state == "RESEARCHING":
                if not self.competitor_store.list_job_evidence(
                        self.channel_key, video_id):
                    comp = self.competitors.attach_to_job(
                        self.registry, self.research_store, video_id)
                    report["step3"] = {
                        "competitors_linked": comp["competitors_linked"],
                        "from_cache": comp["from_cache"],
                        "quota_units": comp["quota_units"]}
                    report["steps"].append("competitors")

                # --- Step 4: VIRAL-SCORE --------------------------------
                self._ensure_stats()
                scored = self.scoring.score_job(video_id)
                report["step4"] = {"scored": scored["scored"],
                                    "topic": scored["topic"]}
                report["steps"].append("scoring")
                state = "SCORING"

            # --- Step 5: generate + audit ------------------------------
            if state in ("SCORING", "GENERATING", "VALIDATING"):
                pack = self.step5.run(
                    video_id,
                    existing_tags=self.existing_tags_fn(video_id))
                report["step5"] = {"pack_id": pack["pack_id"],
                                   "pack_status": pack["pack_status"]}
                report["steps"].append("generator")
                if pack["pack_status"] == "audit_passed":
                    report.update({"outcome": "approval_pending",
                                   "job_state": "APPROVAL_PENDING"})
                else:
                    # Blocked in VALIDATING by the auditor — a human
                    # looks at the findings; nothing advances.
                    report.update({"outcome": "audit_blocked",
                                   "job_state": pack["job_state"]})
                return report

            report.update({"outcome": "no_op", "job_state": state})
            return report
        except _STAGE_ERRORS as exc:
            reason = f"step7 pipeline: {type(exc).__name__}: {exc}"
            self._fail_job(video_id, reason)
            job = self.registry.get_job(self.channel_key, video_id)
            report.update({"outcome": "error",
                           "job_state": job["state"] if job else None,
                           "error": reason})
            return report

    # -- one cycle ---------------------------------------------------------------
    def run_cycle(self) -> dict[str, Any]:
        """Process every eligible job once. Idempotent: a cycle with
        nothing eligible is a clean no-op."""
        results = [self.run_job(job["video_id"])
                   for job in self.eligible_jobs()]
        outcomes: dict[str, int] = {}
        for result in results:
            outcomes[result["outcome"]] = outcomes.get(result["outcome"], 0) + 1
        return {"channel_key": self.channel_key,
                "jobs_processed": len(results),
                "outcomes": outcomes,
                "results": results}


# ---------------------------------------------------------------------------
# Construction (CLI + services); tests inject fakes instead
# ---------------------------------------------------------------------------

def build_runner(cfg: dict[str, Any], db_path: Path | str,
                 creds: Any) -> PipelineRunner:
    registry = VideoRegistry(db_path)
    research_store = ResearchStore(db_path)
    competitor_store = CompetitorStore(db_path)
    scoring_store = ScoringStore(db_path)
    generator_store = GeneratorStore(db_path)

    research_engine = build_research_engine(cfg, registry, creds=creds)
    step2 = Step2Pipeline(cfg, registry, research_store, research_engine)
    competitors = CompetitorEngine(
        cfg, competitor_store, RequestsCompetitorClient(creds))
    scoring = ScoringEngine(cfg, registry, research_store,
                            competitor_store, scoring_store)
    step5 = Step5Pipeline(cfg, registry, research_store, scoring_store,
                          competitor_store, generator_store)

    tag_client = RequestsTagClient(creds)

    def _existing_tags(video_id: str) -> list[str]:
        try:
            return list(tag_client.list_video_tags([video_id])
                        .get(video_id) or [])
        except Exception:
            return []

    return PipelineRunner(
        cfg, registry, step2, research_store, competitors,
        competitor_store, scoring, scoring_store, step5,
        stats_provider=RequestsTagStatsProvider(creds),
        existing_tags_fn=_existing_tags)


def _close_runner(runner: PipelineRunner) -> None:
    for store in (runner.step5.store, runner.scoring_store,
                  runner.competitor_store, runner.research_store,
                  runner.registry):
        try:
            store.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pipeline",
        description="Step 7 — Pipeline Runner (DESIGN-CHATGPT-v2.md "
                    "§6 Step 7): DETECTED -> APPROVAL_PENDING, Mode 1")
    parser.add_argument("--channel", default="gagan_fan_club",
                        help="channel key (config file name in config/channels/)")
    parser.add_argument("--db", default=None,
                        help="override SQLite database path")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true",
                      help="run one pipeline cycle, then exit")
    mode.add_argument("--loop", action="store_true",
                      help="run cycles forever at the config poll "
                           "interval (the systemd service mode)")
    mode.add_argument("--run", metavar="VIDEO_ID",
                      help="advance one watcher-detected job")
    args = parser.parse_args(argv)

    cm = ChannelManager()
    try:
        cfg = cm.load(args.channel)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2

    db_path = args.db or cfg["_paths"]["database_file"]
    try:
        creds = build_credentials(cfg)
    except (AuthRequiredError, AuthSetupError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    runner = build_runner(cfg, db_path, creds)
    feedback_store = FeedbackStore(db_path)
    collector = FeedbackCollector(cfg, runner.registry, feedback_store)
    try:
        if args.run:
            try:
                result = runner.run_job(args.run)
            except Step7Error as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 2
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0 if result["outcome"] in (
                "approval_pending", "audit_blocked", "needs_review",
                "not_eligible") else 1

        def _cycle() -> dict[str, Any]:
            summary = runner.run_cycle()
            try:
                fb = collector.collect_due(RequestsStatsClient(creds))
                summary["feedback_collected"] = len(fb["collected"])
            except Exception as exc:  # feedback never blocks the pipeline
                summary["feedback_error"] = f"{type(exc).__name__}: {exc}"
            return summary

        if args.once:
            print(json.dumps(_cycle(), indent=2, ensure_ascii=False))
            return 0

        interval = cfg["automation"]["poll_interval_minutes"] * 60
        print(f"pipeline loop: cycle every {interval // 60} min — "
              "Ctrl-C to stop", flush=True)
        while True:
            summary = _cycle()
            print(json.dumps(summary, ensure_ascii=False), flush=True)
            time.sleep(interval)
    finally:
        feedback_store.close()
        _close_runner(runner)


if __name__ == "__main__":
    raise SystemExit(main())
