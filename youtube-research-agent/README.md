# YouTube Niche Research Agent

A single-device research assistant. You give it a sample YouTube video, a niche
and optional keywords. It then runs on a schedule:

1. **Understands the sample**: public metadata (and a transcript if you enable
   one), analysed by Claude into a niche profile and a set of search queries.
2. **Discovers videos** with the YouTube Data API v3, without re-processing
   videos it has already seen.
   With in-app search on, the phone also searches each query in the YouTube app;
   the app's order decides what is analysed first, and videos seen only in the
   app are identified by title (capped per day) and added.
3. **Selects and watches**: Claude triages new results. On one DeviceFarm.io
   Android phone, each chosen video is opened (from the app's own search
   results when in-app search is on) and watched for a bounded window or from
   start to end, while screenshots are taken and the transcript is read.
4. **Decides**: Claude classifies each video as **SAVE**, **ANALYSE**,
   **COMMENT DRAFT** or **SKIP**, with scores and an explanation. Comment
   drafts are written from what was watched and from the comments already on
   the video, so they add something new.
5. **Reports and Approve & post**: a Next.js dashboard shows status, results,
   comment drafts, history and daily reports. You can edit a draft and press
   **Approve & post** to publish it on your own channel through the official
   YouTube API.

> **A person approves every comment.** The agent never posts, likes or
> subscribes on its own. A comment is published only when you press
> **Approve & post** on that one draft (with a confirmation, a daily cap per
> campaign and at least 60 s between posts). The phone can open the YouTube app,
> search in it, watch whole videos, tap and swipe, but only to research (search,
> skip ads, close pop-ups, open the description and transcript). Every tap is
> checked against the live screen and refused if it lands on like, subscribe,
> comment, share, save or any other engagement control, and typing is allowed
> only into the YouTube search box
> (see [docs/DEVICEFARM.md](docs/DEVICEFARM.md)).

## Integration status (read this first)

| Integration | Status |
|---|---|
| PostgreSQL, Redis, Celery worker and beat, FastAPI, dashboard | Tested together (local services and `docker compose`). |
| Research workflow (discovery, de-duplication, triage, watching, decisions, drafts, limits, schedule, pause/stop, error recovery) | Tested end to end against real PostgreSQL, with simulated YouTube, Claude and device (98 tests). |
| Claude API | Request shape verified against the SDK with a mocked HTTP transport. **Not exercised against the live API** (no key in the build environment). |
| YouTube Data API v3 | Client verified with a mocked HTTP transport (params, quota accounting, retries, quota errors). **Not exercised against the live API** (no key). |
| Approve & post (Google OAuth, `commentThreads.insert`) | Consent URL, signed state, token exchange and refresh, comment insert and error mapping, encrypted token storage, caps and double-post protection tested against simulated Google endpoints. **Not exercised against real Google** (no OAuth client in the build environment). |
| DeviceFarm.io phone | **Not tested on a real device.** Uses standard ADB from DeviceFarm's Automation add-on; DeviceFarm's REST/MCP endpoints could not be confirmed and are not used. Details: [docs/DEVICEFARM.md](docs/DEVICEFARM.md). |

## Architecture

```
 Next.js dashboard ──(server-side proxy, adds API token)──▶ FastAPI (/api)
                                                              │
                         PostgreSQL ◀── SQLAlchemy ───────────┤
                                                              │ enqueue
 Celery beat ── scheduler_tick (every 60 s) ──▶ Redis ──▶ Celery worker (MAX_PARALLEL_RUNS, one run per phone)
                                                              │
              ┌───────────────────────────────┬───────────────┴────────────────┐
              ▼                               ▼                                ▼
   YouTube Data API v3             Claude API (structured outputs)     DeviceFarm phone (ADB)
   search.list / videos.list       sample analysis, triage, decisions  open URL, screenshot, stop
```

* `backend/app/agent/research.py`: the research session (steps A-D).
* `backend/app/agent/scheduler.py`: operating hours, daily limits, intervals,
  stale-session recovery, one session at a time.
* `backend/app/services/claude.py`: prompts and Pydantic output schemas.
* `backend/app/services/youtube.py`: read-only YouTube client.
* `backend/app/services/device.py`: restricted ADB controller.
* `backend/app/models.py` and `alembic/`: the database schema (users,
  device_connections, research_campaigns, agent_settings, sample_videos,
  discovered_videos, video_analyses, comment_drafts, research_sessions,
  activity_logs).

### How Claude makes decisions

Every Claude call returns a validated Pydantic object (structured outputs), so
nothing is parsed from free text:

* **Sample analysis**: niche, summary, subtopics, keywords, audience, format,
  and 8-12 varied search queries.
* **Triage** (metadata only, batched): 0-100 relevance score and whether a
  video deserves a deeper look. Low scores are recorded as `SKIP` with the reason.
* **Evaluation** (metadata, optional transcript, and the screenshots captured
  during playback): relevance, quality, similarity to the sample, audience
  interest and novelty (each 0-10), "offers something new", "deserves further
  analysis", key topics, discussion points, insights, decision and explanation.
  The prompt includes the last 20 researched videos, so novelty and repetition
  are judged in context rather than by a fixed rule.

Model: `claude-opus-5-5` (configurable with `CLAUDE_MODEL`); effort `medium`
(`CLAUDE_EFFORT`). Server-side refusal fallback (`fallbacks: "default"`, beta
`server-side-fallback-2026-07-01`) is on by default; set
`CLAUDE_SERVER_FALLBACKS=false` on platforms that don't support it. The system
prompt is prompt-cached.

### Continuous operation

* Celery beat runs `scheduler_tick` every 60 s. A running campaign starts a
  session when it is inside its **operating hours and days** (in its own time
  zone), the **session interval** has elapsed, **daily limits** are not reached,
  and the device is free.
* **Daily limits** (sessions, discovered videos, analyses, device watches,
  YouTube quota units) reset at local midnight. When they are reached the agent
  shows *daily limit reached* and resumes automatically the next day.
* **Errors**: YouTube and Claude transient errors are retried with backoff. A
  failed session is retried after ~5 minutes. If the device fails, analysis
  continues from metadata only. A YouTube quota error stops discovery but still
  analyses the backlog. Sessions stuck for more than 2 hours (for example after
  a worker crash) are marked aborted.
* **Pause** stops before the next video (the current one finishes). **Resume**
  continues. **Stop** halts; **Start** begins again.

## Requirements

* Docker and Docker Compose, **or** Python 3.12, Node.js 22, PostgreSQL 16,
  Redis 7 and `adb`.
* An Anthropic API key, from the [Claude Console](https://platform.claude.com/).
* A YouTube Data API v3 key: Google Cloud Console, then *APIs & Services*,
  enable "YouTube Data API v3", then *Credentials*, then *API key*. Restrict
  the key to that API. The default free quota is 10,000 units/day; a search
  costs 100 units.
* Optional: a DeviceFarm.io phone running Android 11 or later with the
  **Automation add-on** (ADB) enabled.

## Deploy online (Railway)

To run everything in the cloud with a password-protected dashboard URL, follow
[docs/DEPLOY_RAILWAY.md](docs/DEPLOY_RAILWAY.md).

## Installation with Docker (recommended)

```bash
cd youtube-research-agent
cp .env.example .env        # fill in ANTHROPIC_API_KEY, YOUTUBE_API_KEY,
                            # DEVICE_ADB_ADDRESS (+ login command), POSTGRES_PASSWORD
docker compose up -d --build
```

* Dashboard: http://localhost:3000
* API docs (OpenAPI): http://localhost:8000/docs

`migrate` runs `alembic upgrade head` before the API, worker and beat start.
Logs: `docker compose logs -f worker`.

## Local development

```bash
# Backend
cd backend
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
export DATABASE_URL=postgresql+psycopg://research:research@localhost:5432/research
export REDIS_URL=redis://localhost:6379/0
alembic upgrade head
uvicorn app.main:app --reload                                    # API on :8000
celery -A app.worker.celery_app worker --loglevel=info   # concurrency = MAX_PARALLEL_RUNS
celery -A app.worker.celery_app beat --loglevel=info

# Dashboard
cd ../dashboard
npm install
BACKEND_URL=http://localhost:8000 npm run dev                    # on :3000
```

All backend settings are environment variables; see `.env.example` and
`backend/app/config.py`.

## Tests

The tests need a PostgreSQL database (default
`postgresql+psycopg://research:research@localhost:5432/research_test`; override
with `TEST_DATABASE_URL`). They run the migrations themselves.

```bash
cd backend && pytest -q
cd dashboard && npx tsc --noEmit && npm run build
```

They cover the full workflow through the HTTP API, de-duplication, query
rotation, triage, device watching and failure fallback, scheduler hours, limits
and day rollover, pause/stop mid-session, Claude outage and retry, YouTube quota
exhaustion, niche change, extra samples, draft review, daily reports, API token
auth, the YouTube client, the ADB controller, and the Claude request shape.

## Using it

1. **New campaign**: paste a sample video URL, the niche, and optional keywords.
   The sample is analysed straight away.
2. **Start**: runs a session now, then on schedule. Watch the *Agent* card for
   the live state.
3. **Videos** tab: filter by decision, and click a video for scores, topics and
   insights.
4. **Comment drafts**: connect your YouTube channel once (**Connect YouTube**),
   then for each draft: edit it if you like and press **Approve & post**, or
   **Approve only** (to post by hand later), or **Reject**. Posted comments
   move to the *Posted* filter with a link to the comment on YouTube.
5. **Settings**: operating hours and days, time zone, interval, daily limits,
   watch window, comment drafts on or off.
6. **Change niche** re-analyses the sample and regenerates search queries.
   **Submit another sample** adds a new reference video, and its queries are
   tried first.

## Suggestions mode (optional)

Settings checkbox: **When the YouTube quota budget is used up, keep researching
from YouTube's suggestions on the phone**. When a campaign's daily quota
budget is spent, the session starts from the campaign's latest saved (or
analysed) video on the phone, reads the video cards YouTube suggests under
it (title, channel, length, views, age), lets Claude pick the most relevant
one above *Minimum relevance to analyse*, taps it (the tap is checked), watches
it and decides, then continues from that video's suggestions. It stops at the
session's analysis cap, the daily watch/discovery limits, the session's
watching time, or when no suggestion is relevant enough. No YouTube API quota
is used.

The app does not show a video's id, so these videos are stored under a
temporary `app-…` id with the card's rounded numbers, and get no comment
drafts (a comment needs the real id). On a later day with quota to spare, the
agent looks each one up by exact title and channel (≈101 units, within *Daily
lookups of videos seen only in the app*) and fills in the real id and exact
stats. Watching is the only action; the engagement guard is unchanged.

## Setting up Approve & post (optional)

1. In [Google Cloud Console](https://console.cloud.google.com/): create or pick
   a project, enable **YouTube Data API v3**, and configure the OAuth consent
   screen (External; add your own Google account as a test user while the app
   is unverified).
2. Create credentials: **OAuth client ID**, type **Web application**, with the
   authorised redirect URI
   `<PUBLIC_DASHBOARD_URL>/api/youtube/oauth/callback`
   (for local use: `http://localhost:3000/api/youtube/oauth/callback`).
3. Set in `.env`: `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`,
   `PUBLIC_DASHBOARD_URL`, and `TOKEN_ENCRYPTION_KEY` (at least 32 random
   characters, e.g. `openssl rand -base64 48`; keep it stable, it decrypts the
   stored grant). Restart the API.
4. In the dashboard, open **Comment drafts** and press **Connect YouTube**.
   Sign in with the Google account that owns the channel you want to post as.

Scope requested: `https://www.googleapis.com/auth/youtube.force-ssl` (required
by `commentThreads.insert`). Posting costs 50 quota units per comment, from the
OAuth project's quota. **Disconnect** revokes the grant at Google and deletes it.

## Deployment

* **Single host (VM)**: `docker compose up -d --build` on a VM that can reach
  the DeviceFarm ADB endpoint. Ports are bound to `127.0.0.1`. Put a reverse
  proxy with TLS and authentication (for example Caddy or nginx with basic auth
  or SSO) in front of port 3000, and set `API_AUTH_TOKEN` so the API refuses
  requests that don't come through the dashboard.
* **Managed services**: point `DATABASE_URL` and `REDIS_URL` at managed
  PostgreSQL and Redis, run `alembic upgrade head` once per release, then
  deploy the `backend` image three times (API, `celery … worker`,
  `celery … beat`; run exactly **one** beat and **one** worker; the worker
  runs `MAX_PARALLEL_RUNS` research runs at once, each on its own phone) and the `dashboard` image with `BACKEND_URL` and `API_AUTH_TOKEN`.
* Back up the PostgreSQL volume; it holds all research history.

## Safety and compliance

* Read-only YouTube Data API usage, authenticated with your API key; quota is
  tracked per session and capped per day.
* No automated engagement: the agent never posts, likes or subscribes. The
  only write action is a person pressing **Approve & post** on one draft,
  which posts that one comment through the official API on their own channel,
  subject to a confirmation, a daily cap and spacing between posts. The phone
  cannot type into a comment box or tap engagement controls at all.
* Device playback is for research, can be limited to a short window, and can be
  disabled.
* No bypassing of device security or platform restrictions; the device is
  driven only through the vendor-provided ADB access.
* Secrets come only from environment variables; `.env` is git-ignored.
* You are responsible for using YouTube and DeviceFarm.io within their terms.
  In particular, review YouTube's Terms of Service and API Services Terms, and
  avoid signed-in watching on the device (see docs/DEVICEFARM.md).
