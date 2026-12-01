# Step 6 — Publisher / Automatic Application (run instructions)

Design: `DESIGN-CHATGPT-v2.md` (§1.8 Approval Policy, §1.9 Publisher,
§1.10 Verification, §4 Mode 1, §5 Safety Rules, §6 Step 6).
Mode 1 (supervised) only: a pack is applied **only** when the Step 5
auditor's latest verdict is PASS **and** Boss's approval for that
exact pack content is recorded. Visibility is never touched — the
full existing `status` (incl. `privacyStatus`) is re-sent unchanged.

## Why a scope upgrade was needed

`videos.update` requires `https://www.googleapis.com/auth/youtube.force-ssl`.
The Step 1 token was granted `youtube.readonly` only, so:

- `config/channels/gagan_fan_club.json` → `oauth.scopes` is now
  `[youtube.readonly, youtube.force-ssl]`;
- `upload_watcher --auth` gained **`--reauth`**, which forces a fresh
  authorization URL even though a token exists (a refresh can never
  add scopes — only a new consent grants them). The pending-verifier
  persistence is unchanged: `start_auth` writes
  `config/tokens/.gagan_fan_club_oauth_pending.json` (chmod 600) and
  `--auth --code <CODE>` finishes the exchange exactly as in Step 1.

## Layout

```
agents/publisher.py        approval gate, publisher, rollback, CLI
agents/upload_watcher.py   --reauth added to the --auth flow
database/viral_seo.db      new tables pack_approvals,
                           publish_snapshots, publish_runs
                           (Steps 1-5 tables intact — 227 videos)
tests/test_step6.py        credential-free unit tests (14, faked API)
```

## Safety behaviour (all covered by tests)

- **Approval gate:** `--apply` refuses without (a) a PASSING latest
  audit and (b) an approval row whose **pack fingerprint** (SHA-256
  of title+description+tags) matches the current pack — regenerating
  a pack invalidates old approvals. `--approve` itself refuses in
  any state other than APPROVAL_PENDING or without a passing audit.
- **Validate before write (§5 rule 2):** token channel ==
  config `channel_id`, the API returns the exact target video, and
  the video's `snippet.channelId` == config channel. Mismatch aborts
  before any state change or write.
- **Snapshot before write (§1.9):** the complete pre-write resource
  (id+snippet+status, raw) is stored in `publish_snapshots`
  (`kind='pre_apply'`) *before* `videos.update` is called.
- **Field preservation:** the update body is the resource as read,
  with only `snippet.title/description/tags` replaced — `categoryId`,
  `defaultLanguage`, and everything else go back verbatim;
  `status` is re-sent byte-identical, so an Unlisted video stays
  Unlisted.
- **Verification (§1.10):** the video is re-fetched; title,
  description, tags must equal the pack exactly and `privacyStatus`
  must equal the snapshot's. Match → job VERIFIED. Mismatch or API
  error → job FAILED with the reason in `jobs.error` and a
  `publish_runs` row; the snapshot stays for rollback.
- **Rollback:** `--rollback` snapshots the current state
  (`kind='pre_rollback'`), restores the latest `pre_apply` snapshot
  with one `videos.update`, re-fetches and verifies snippet+status
  equality. Job state is deliberately not rewound (a FAILED job can
  be requeued FAILED → DETECTED by hand if a fresh run is wanted).
- Quota: `videos.update` costs **50 units** per call (§8); an apply
  is 1 update + 2 reads, a rollback the same.

## Verification fix (live-run correction, 2026-12-01)

The first live applies on `0WY_K69fMao` failed verification twice
(`publish_runs` #1 and #2) before #3 verified. Two properties of the
real API caused the mismatches, and `verify_applied` now encodes
both — this note is the documentation the fix round originally
shipped without:

- **Tag order carries no meaning.** Verification re-reads the video
  after the write (it never trusts the `videos.update` response
  body), and the re-fetched `snippet.tags` come back **sorted
  alphabetically**, whatever order was sent. Comparing tag lists in
  order therefore reported a "mismatch" on a write that had in fact
  landed exactly. Tags are now compared **order-insensitively**
  (sorted list vs sorted list); title and description are still
  compared byte-for-byte, and `privacyStatus` must equal the
  snapshot's.
- **The re-fetch is the arbiter — and it can lag.** Because the
  verdict rests entirely on a fresh read, a re-fetch that still
  serves the pre-update (stale) resource shows up as a mismatch,
  not as a silent pass. The pipeline treats that honestly: the job
  lands FAILED with the diff recorded and the rollback snapshot
  kept, instead of retrying blindly or trusting the write. (Runs
  #1/#2 are preserved in `publish_runs` as exactly this record;
  run #3, after the order-insensitive fix, verified cleanly with
  the video still Unlisted.)

Regression coverage: `tests/test_step6.py` compares tags
order-insensitively against the faked transport, and a corrupted
write still lands FAILED with the diff.

## Live-run sequence (parent executes — consent needs the browser)

Test target: unlisted video `0WY_K69fMao`, job in APPROVAL_PENDING,
pack #1 audit-PASSED (Step 5 live run).

```bash
cd ~/workspace/seo-agent
```

**1. Authorization URL (already generated 2026-12-01 by the Step 6
build; the PKCE verifier is persisted on disk):**

```
https://accounts.google.com/o/oauth2/auth?response_type=code&client_id=YOUR_CLIENT_ID.apps.googleusercontent.com&redirect_uri=http%3A%2F%2Flocalhost%3A8765%2F&scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fyoutube.readonly+https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fyoutube.force-ssl&state=jZq1skoPNuvx7KVzMsSO3H3HIONCuE&code_challenge=BzBPwY2wWO2M5oXFKXNrI3yQMega5eugdRR9g8n79JI&code_challenge_method=S256&access_type=offline&prompt=consent&include_granted_scopes=true
```

Open it signed in as the channel owner (owner@example.com),
approve BOTH scopes, and copy the `code` value out of the
`http://localhost:8765/?code=...` address (the page cannot load —
expected). If this URL has expired, regenerate it with:

```bash
./venv/bin/python -m agents.upload_watcher --auth --reauth --channel gagan_fan_club
```

**2. Finish the exchange** (saves the upgraded token, verifies the
channel — expect `OAuth OK — channel confirmed: YOUR_CHANNEL_ID`):

```bash
./venv/bin/python -m agents.upload_watcher --auth --code <CODE> --channel gagan_fan_club
```

**3. Record Boss's Mode 1 approval** (DB only, no API call — expect
`Approval #1 recorded for 0WY_K69fMao (pack #1) by boss ...`):

```bash
./venv/bin/python -m agents.publisher --approve 0WY_K69fMao
```

**4. Apply** (snapshot → `videos.update` → re-fetch + verify — expect
`Video: 0WY_K69fMao  job state: VERIFIED  verified: True`, exit 0):

```bash
./venv/bin/python -m agents.publisher --apply 0WY_K69fMao
```

**5. Verify the outcome:**

```bash
./venv/bin/python -m agents.publisher --show 0WY_K69fMao
# expect: job state VERIFIED; Snapshot #.. kind=pre_apply;
#         Run #.. apply -> verified
./venv/bin/python -m agents.generator --show 0WY_K69fMao   # the pack that was applied
```

The video must still be **Unlisted** afterwards (check in Studio or
via the snapshot/run detail — the verifier asserts `privacyStatus`
did not change). Rollback at any point:

```bash
./venv/bin/python -m agents.publisher --rollback 0WY_K69fMao
```

Exit codes: `0` = done/verified, `1` = ran but verification failed
(job FAILED, diffs printed), `2` = gate/config/state error (nothing
written).

## Tests — 100/100 PASS (86 previous + 14 new)

Snapshot-before-write ordering (asserted from inside the fake's
update call), field + privacy preservation, exact-match verification,
corrupted write → FAILED with diff, API error → FAILED with snapshot
kept, apply-without-approval refused, approval refused without a
passing audit / in the wrong state / for changed pack content,
wrong-channel token refused, foreign-owned video refused,
double-apply refused, rollback restores exactly + refuses with no
snapshot. All against a faked `PublishService` — zero live writes.

## Honest notes

- The live apply HAS now been run (2026-12-01, after the
  scope-upgrade consent above): `0WY_K69fMao` → VERIFIED with the
  audit-passed pack applied and the video still Unlisted. The two
  failed verification attempts that preceded it are what the
  "Verification fix" section above documents.
- `videos.update` sends the snippet exactly as `videos.list` returned
  it (plus the three replaced fields). YouTube ignores read-only
  snippet fields on update; if the live call ever rejects one, the
  job lands FAILED with the API message and the snapshot intact —
  nothing is silently half-applied.
