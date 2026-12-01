# Step 1 — Channel Manager + Upload Watcher (run instructions)

Design: `DESIGN-CHATGPT-v2.md` (§1.1, §1.2, §1.3, §5). This step only **detects**
uploads and creates jobs — no SEO is generated or applied yet (Steps 2–6).

## Layout

```
config/channels/gagan_fan_club.json   per-channel config (channel_id = TO_BE_CONFIRMED)
config/client_secrets.json            OAuth client secrets  ← owner creates (see below)
config/tokens/gagan_fan_club_token.json  per-channel token  ← created by --auth
agents/channel_manager.py             config load + validation
agents/upload_watcher.py              polling, SQLite registry, state machine, CLI
database/viral_seo.db                 created on first run
logs/                                 (used by later steps)
tests/test_step1.py                   credential-free unit tests
```

## Setup

```bash
cd ~/workspace/seo-agent
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

## Tests (no credentials needed)

```bash
./venv/bin/python -m unittest discover -s tests -v
```

## One-time OAuth setup — OWNER ONLY (blocked until Boss does this)

The watcher can only see Unlisted uploads with an authenticated token, and
Google sign-in approval belongs to the channel owner (owner@example.com).
Muse cannot and will not fabricate or borrow credentials — and the tokens
under `~/.config/tg-yt-agent/` belong to *other* channels and are never reused.

1. In [Google Cloud Console](https://console.cloud.google.com/): create (or
   pick) a project → enable **YouTube Data API v3** → *APIs & Services →
   Credentials → Create Credentials → OAuth client ID → Desktop app* →
   download the JSON.
   - ⚠️ Set the OAuth consent screen to **Published** (not "Testing") —
     in Testing mode refresh tokens die after 7 days.
   - Add `owner@example.com` as the sign-in account when prompted.
2. Save the downloaded file as `config/client_secrets.json` in this folder.
   (Done 2026-12-01: the existing Desktop-app client from
   `~/.config/tg-yt-agent/client_secret.json` was copied here, chmod 600 —
   same app identity, separate per-channel token, as with the other agent.)
3. Run the auth — it is a **manual copy-paste flow** (headless VM, no local
   browser):

   ```bash
   ./venv/bin/python -m agents.upload_watcher --auth --channel gagan_fan_club
   ```

   This prints an authorization URL. Open it in a browser signed in as
   `owner@example.com`, approve, and copy the `code` value from the
   `http://localhost:8765/?code=...` address the browser lands on (the page
   itself won't load — nothing listens there; the code is in the address
   bar). Paste it at the prompt, or finish later with
   `--auth --code <CODE>`. The flow then verifies the channel via
   `channels.list(mine=true)`, writes the real `channel_id` back into the
   config (replacing `TO_BE_CONFIRMED`), and saves the token to
   `config/tokens/gagan_fan_club_token.json` (chmod 600).
   - ⚠️ If consent fails with `access_blocked`, the Cloud project's OAuth
     consent screen is in "Testing" mode and `owner@example.com` is not a
     listed Test User — add it under *APIs & Services → OAuth consent
     screen → Test users* (or publish the consent screen) and retry.

## Running the watcher

```bash
# single poll (cron-friendly)
./venv/bin/python -m agents.upload_watcher --once --channel gagan_fan_club

# continuous loop (interval from config: 5 minutes)
./venv/bin/python -m agents.upload_watcher --loop --channel gagan_fan_club

# manual registration of one video (no API call)
./venv/bin/python -m agents.upload_watcher --video VIDEO_ID --channel gagan_fan_club
```

**First poll = baseline.** The first-ever `--once` registers all existing
videos (164) as known and creates **zero** jobs. Only uploads appearing
*after* that create a job (state `DETECTED`). Re-polls are deduped on
video ID — a video can never receive a second job.

Cron example (every 5 min, matching config):

```cron
*/5 * * * * cd ~/workspace/seo-agent && ./venv/bin/python -m agents.upload_watcher --once --channel gagan_fan_club >> logs/watcher.log 2>&1
```

(Don't install the cron until `--auth` is done and one manual `--once` has
been verified — an unauthenticated run exits with code 2 and a clear
`AuthRequiredError` message, by design.)

## Safety behaviour in this step

- Token's channel ID is checked against the config before every poll; a
  mismatch aborts with `ChannelMismatchError`.
- Private uploads are skipped (config `process_private: false`); Unlisted
  uploads create jobs (`process_unlisted: true`).
- The watcher never modifies any video — it has no write calls at all in
  Step 1, and its OAuth scope is `youtube.readonly`. Publishing/writes
  arrive only in Step 6, behind the approval policy.
