# Step 7 — End-to-End Automation + Multi-Channel Readiness (run instructions)

Design: `DESIGN-CHATGPT-v2.md` (§1.3, §4 Mode 1, §5, §6 Step 7, §8).
The full chain now runs unattended **up to APPROVAL_PENDING**:
a new upload is detected within ~5 minutes, researched, scored,
packed and audited — and then it waits for Boss. Applying still
needs a recorded Mode 1 approval + the Step 6 publisher, and
visibility is never touched.

## Layout

```
agents/pipeline.py     runner: chains Steps 2-5 per job (no new SEO logic)
agents/feedback.py     post-apply statistics snapshots (+0/+7/+14/+30 days)
agents/status.py       read-only status report (incl. the warning below)
systemd/               the two unit files, as installed
config/service.env     proxy + CA-bundle env for the services (chmod 600)
tests/test_step7.py    credential-free unit tests (10)
database/viral_seo.db  new table video_feedback (Steps 1-6 tables intact)
```

## The pipeline runner

- **Eligible jobs:** only watcher-detected uploads
  (`videos.origin = 'detected'`) in a mid-pipeline state. Baseline /
  manual jobs are explicit-instruction work (DESIGN §1.2) and are
  never picked up automatically — not even by `--run`. On the real
  channel today the runner therefore finds **zero** jobs: the 227
  baselined videos have no jobs, and the two smoke-test jobs are
  baseline-origin (one VERIFIED, one left in RESEARCHING by hand —
  the runner deliberately leaves it alone).
- **Per job:** Step 2 research (DETECTED → RESEARCHING) → Step 3
  competitor attach → Step 4 scoring (tag census ensured first) →
  Step 5 generate + audit → **APPROVAL_PENDING** on a passing audit.
  An audit-blocked pack stays in VALIDATING with its findings; a
  needs-review topic lands in FAILED with its `needs_review:` reason
  and is skipped forever after — never guessed.
- **Resumable:** every stage is entered from the job's persisted
  state, so a crash mid-pipeline is continued from exactly that
  state next cycle; any other stage error lands the job in FAILED
  with the reason recorded (manual requeue: FAILED → DETECTED).
- Idempotent: a cycle with nothing eligible is a clean no-op.

```bash
./venv/bin/python -m agents.pipeline --once          # one cycle
./venv/bin/python -m agents.pipeline --run VIDEO_ID  # one detected job
./venv/bin/python -m agents.pipeline --loop          # service mode
```

## Always-on services (installed + verified 2026-12-01)

| service | runs | verified by |
|---|---|---|
| `seo-agent-watcher` | `upload_watcher --loop` (5-min polls) | journal poll summary + `channel_state.last_poll_at` advancing (11:34 UTC poll: 0 new jobs — correct, no new uploads) |
| `seo-agent-pipeline` | `pipeline --loop` (cycle every 5 min + feedback collection) | journal cycle line: `jobs_processed: 0`, `feedback_collected: 1` |

Units were installed via `/proc/1/root/etc/systemd/system/`
(the exec shell's `/etc` is an overlay PID 1 does not see — the
AGENTS.md lesson), then `daemon-reload` + `enable --now`. Both are
`active/running` with `Restart=always`.

**Why `config/service.env` exists:** systemd services do not
inherit this shell's environment, and on this VM (a) direct egress
is intercepted — requests must use the egress proxy — and (b) the
proxy's TLS is signed by a local CA that `requests` only trusts via
the bundle env vars. The env file therefore carries the proxy URLs
in **credential-free form** (verified working — no secret is stored
in it) plus `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` / `CURL_CA_BUNDLE`
pointing at the egress CA bundle. The services run the workspace
venv python from the project directory, as root, like the other
bots on this VM.

```bash
systemctl status seo-agent-watcher seo-agent-pipeline
journalctl -u seo-agent-pipeline -f
```

**Reboot caveat (observed 2026-12-01):** the VM restarted minutes
after the first install and the brand-new units were gone afterwards
(the platform restored its long-standing units, e.g.
`tg-upload-bot`, from its own mechanism, but not these). The units
were reinstalled and re-verified (fresh poll + cycle, both
`enabled`/`active`). If a future runtime restart drops them again,
reinstall from the checked-in copies — one command:

```bash
cp systemd/seo-agent-*.service /proc/1/root/etc/systemd/system/ \
  && systemctl daemon-reload \
  && systemctl enable --now seo-agent-watcher seo-agent-pipeline
```

## Performance feedback loop (collection only)

For every VERIFIED video, `video_feedback` records statistics
(views / likes / comments) on this schedule, anchored to Step 6's
verified apply time (`publish_runs`, action `apply` / status
`verified` — never guessed):

- **+0 days** — the baseline at apply time. Step 6's snapshots hold
  `snippet,status` only (no `statistics`), so the baseline is a
  dedicated 1-unit `videos.list?part=statistics` read. For the one
  video verified before Step 7 existed (`0WY_K69fMao`, applied
  2026-12-01 11:27 UTC) the pipeline service collected the baseline
  on its first cycle the same day (11:34 UTC; the video is an
  unlisted ingestion test, so its counts are genuinely 0).
- **+7 / +14 / +30 days** — follow-ups, collected automatically by
  the pipeline service when due.

Nothing in the loop changes any video or score — it exists so a
future, deliberate design step has real outcome data (DESIGN §8).

```bash
./venv/bin/python -m agents.feedback --feedback-due   # what is due (DB only)
./venv/bin/python -m agents.feedback --collect        # collect due snapshots
./venv/bin/python -m agents.feedback --show VIDEO_ID  # one video's timeline
```

## Status report

```bash
./venv/bin/python -m agents.status          # this channel
./venv/bin/python -m agents.status --all    # every configured channel
./venv/bin/python -m agents.status --json
```

Per channel: baseline size + last poll, jobs by state, packs
awaiting Boss's Mode 1 approval, token presence + scopes, feedback
progress — and the warning below, which is part of the report on
purpose.

## ⚠ OAuth Testing mode — the refresh token expires ~2026-12-08

The Google Cloud OAuth app (**"JatinBots Uploader"**, project
`your-project-id`, owned by project-owner@example.com) is
still in **Testing** publishing status. Google expires a Testing
app's refresh tokens **~7 days after grant**; this token was granted
**2026-12-01**, so the watcher and pipeline will lose API access
around **2026-12-08** unless the app is published first. (When it
expires: re-run `./venv/bin/python -m agents.upload_watcher --auth
--reauth --channel gagan_fan_club` and finish with `--auth --code
<CODE>` after a fresh consent — that buys another 7 days.)

**To publish the app (Boss/parent action — needs the Cloud Console;
do not attempt from the agent):**

1. Create the two public pages the Branding screen requires (any
   stable public URLs): an **Application home page** (one page
   saying what the app is — e.g. a page on the channel's site or a
   published doc) and an **Application privacy policy link** (a page
   stating the app reads/manages only the owner's own YouTube
   channel metadata via the YouTube Data API and stores tokens
   locally).
2. Open `console.cloud.google.com` signed in as
   **project-owner@example.com**, select project
   **your-project-id**.
3. Go to **Google Auth Platform → Branding** (older UI: APIs &
   Services → OAuth consent screen). App name ("JatinBots
   Uploader") and support email are already set; fill in
   **Application home page** and **Application privacy policy link**
   from step 1, add the developer contact email if asked, and
   **Save**.
4. Go to **Audience** (same console area) → **Publish app** →
   confirm. Publishing status becomes "In production".
5. Recommended once, right after publishing: mint a fresh refresh
   token under production status —
   `./venv/bin/python -m agents.upload_watcher --auth --reauth
   --channel gagan_fan_club`, approve the consent, then
   `--auth --code <CODE>`. Production refresh tokens do not carry
   the 7-day expiry.
6. Note: because the app requests sensitive YouTube scopes, Google
   may separately ask for **verification** to remove the
   "unverified app" consent warning. That is a longer review and is
   NOT required to remove the token expiry — publishing (step 4)
   is what removes the expiry.

## Multi-channel readiness

Nothing channel-specific exists outside `config/channels/*.json` +
the per-channel token file. Proven by
`test_dummy_second_channel_by_config_alone`: a dummy second channel
config (fresh temp dir, `channel_id` still `TO_BE_CONFIRMED`) loads
through `ChannelManager`, and both the `UploadWatcher` (baseline
poll over a fake service) and the full `PipelineRunner` stack
instantiate and run for it with zero code changes. Adding a real
second channel later = one new config file + that channel's own
`--auth` consent (and, per the warning above, it should be added as
a test user / use the published app).

## Tests — 113/113 PASS (103 previous + 10 new)

Runner: happy path to APPROVAL_PENDING with the exact legal
transition chain asserted from `job_events`; needs-review → FAILED
+ skipped; baseline/manual jobs never picked up; resume from
ANALYZING (mid-chain), RESEARCHING and SCORING with no repeated
transitions. Feedback: due offsets anchored to the apply time
(0/7/14/30), collection stores + clears due, non-verified jobs
never scheduled. Multi-channel: dummy config above. Status: fields
populate from a real store layout, warning present.

## Honest notes

- The end-to-end "one real upload flows to VERIFIED" proof remains
  the Step 6 live run on the unlisted test video; Step 7's runner
  has (correctly) processed **zero** real jobs so far, because no
  new upload has arrived since the baseline and the runner does not
  manufacture work from the back catalogue.
- The watcher will crash-loop (systemd restarts it) if the token
  dies at the ~7-day Testing expiry — visible in `agents.status`
  as a stale `last_poll_at`. Publishing the app (above) is the fix.
