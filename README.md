# SEO Agent — your own vidIQ-style tool (free, no credits)

An automatic SEO assistant for a YouTube channel. When a new video is uploaded,
it detects the topic, researches keywords, studies the top competing videos,
scores every keyword with a **VIRAL-SCORE (0–100)**, and builds a ready
title + tags pack. **It never applies anything by itself** — a pack is applied
only after the channel owner's approval (supervised Mode 1), with a snapshot
taken first and one-command rollback.

Built for an exam-maths channel (SSC / Bank / Railway), but the channel is
just a config file — any channel can use it.

## How it works

```
DETECTED -> ANALYZING -> RESEARCHING -> SCORING -> GENERATING -> VALIDATING
-> APPROVAL_PENDING -> (owner approval) -> APPLYING -> VERIFIED
```

- **Upload Watcher** — polls the channel's uploads playlist (~5 min), detects
  Public and Unlisted uploads, keeps a baseline registry of all videos.
- **Topic Detector** — reads the chapter/topic from the video title
  (word-boundary matching against your topic list; no match = stops, never guesses).
- **Research** — keyword candidates from YouTube search suggestions (depth-2)
  and the channel's own tags/titles. Every candidate carries its evidence.
- **Competitors** — the top-20 most-viewed videos on the same topic, cached 24 h.
- **VIRAL-SCORE** — `0.35*Demand + 0.25*CompetitionWeakness + 0.25*Relevance
  + 0.10*CompetitorEvidence + 0.05*ChannelFit`. Bands: 85+ exceptional,
  70+ high, 55+ good, 40+ moderate, 25+ weak, below 25 never used.
  Honest note: no free source gives real search volume — this score is an
  evidence-based estimate, not a paid database number.
- **Generator + Auditor** — builds the pack (keeps the video's own title
  identity, adds hook segments from top keywords), then an independent audit
  re-checks limits, duplicates, invented tags, competitor channel names and spam.
- **Publisher** — approval is bound to the pack's content fingerprint;
  snapshot -> apply -> re-read verify -> rollback if needed.
- **Feedback** — view snapshots at +7/+14/+30 days after an apply.

**The tag rule everyone gets wrong:** YouTube's 500-character tag limit counts
a tag containing spaces as if it were wrapped in quotes (+2 chars).
Effective length = `sum(len(tag) + 2 if it has a space) + commas` must be <= 500.

## Requirements

- Python 3.11+
- A Google account that owns/manages the YouTube channel
- A Google Cloud project with the **YouTube Data API v3** enabled

## Setup

### 1. Get the code and install

```bash
git clone <this-repo-url> seo-agent
cd seo-agent
python -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 2. Create your own Google OAuth client

1. Go to [Google Cloud Console](https://console.cloud.google.com), create a
   project, and enable **YouTube Data API v3**.
2. Google Auth Platform -> Clients -> create an **OAuth client (Desktop app)**.
3. Download the JSON and save it as `config/client_secrets.json`
   (see `config/client_secrets.example.json` for the shape).
4. If the app stays in **Testing** mode, refresh tokens expire after ~7 days.
   For a permanent token, add a homepage URL and a privacy-policy URL on the
   Branding page and **Publish** the app (Audience page), then do the consent
   in step 4 once more.

### 3. Configure your channel

```bash
cp config/channels/example_channel.json config/channels/my_channel.json
```

Edit it: `channel_id`, `channel_name`, `channel_key`, `owner_account`,
`oauth.token_file`, and `topic_keywords` (the chapters/subjects your titles use).

### 4. One-time consent (creates the token)

```bash
./venv/bin/python -m agents.upload_watcher --auth --channel my_channel
```

Open the printed link, sign in as the channel owner, allow access. The browser
then tries to open a `localhost` page that will not load — that is expected.
Copy the `code` value from the address bar and finish:

```bash
./venv/bin/python -m agents.upload_watcher --auth --code <CODE> --channel my_channel
```

You should see `OAuth OK — channel confirmed`. The first run also builds the
baseline registry of all existing videos (they are never auto-processed;
only uploads detected afterwards become jobs).

### 5. Run it

```bash
./venv/bin/python -m agents.upload_watcher --once --channel my_channel   # detect uploads
./venv/bin/python -m agents.status                                       # status report
```

Or run the two loops as services (see `README-STEP7.md` for systemd units):
`agents.upload_watcher --loop` and `agents.pipeline --loop`. The pipeline
takes a detected job up to APPROVAL_PENDING and stops there.

### 6. Approve and apply a pack

```bash
./venv/bin/python -m agents.publisher --approve <job_id>
./venv/bin/python -m agents.publisher --apply <job_id>
./venv/bin/python -m agents.publisher --rollback <job_id>   # undo, if ever needed
```

## Safety rules built in

- Nothing is ever applied without a recorded owner approval.
- Video visibility (Public/Unlisted/Private) is **never** changed.
- Tokens live only in `config/tokens/` on your machine — they are git-ignored.
  **Never share or commit them: a token is full metadata control of the channel.**
- Test on Unlisted videos first.

## Tests

```bash
./venv/bin/python -m pytest tests/
```

## Docs

- `DESIGN-CHATGPT-v2.md` — the architecture this was built from.
- `README-STEP2.md` ... `README-STEP7.md` — build notes for every step,
  including the mistakes found live (the 500-char tag rule came from a real
  YouTube 400 error).

## License

Personal project — use it for your own channel, share improvements back.
