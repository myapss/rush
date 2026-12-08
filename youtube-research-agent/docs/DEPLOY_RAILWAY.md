# Deploy on Railway

This runs the whole stack online: PostgreSQL, Redis, the API, the Celery worker
(the one that drives the phone), the scheduler, and the password-protected
dashboard. Only the dashboard gets a public URL. Everything else talks over
Railway's private network.

```
browser ──https──▶ dashboard (public, password) ──private──▶ api ──▶ Postgres
                                                              │       Redis
                    worker (1 replica) ──ADB/TCP──▶ DeviceFarm phone
                    beat   (1 replica)  schedules runs
```

## Cost

You need the Hobby plan ($5/month, which includes $5 of usage). Six small
services that are mostly idle usually come to about $5–15 a month in total.
Claude, YouTube API and DeviceFarm costs are billed separately.

## 1. Create the project

1. In Railway: **New Project → Deploy from GitHub repo** and pick this repository.
   That first service becomes `api`. You'll add the others below.
2. **+ New → Database → PostgreSQL**, then **+ New → Database → Redis**.
   Keep their default names `Postgres` and `Redis`, because the variables
   below refer to them.

## 2. Create the four app services

Create each service from the same GitHub repo with **+ New → GitHub Repo**.
Then open its **Settings** and set these fields:

| Service name | Root directory | Config file path |
|---|---|---|
| `api` | `/youtube-research-agent/backend` | `/youtube-research-agent/backend/railway.api.toml` |
| `worker` | `/youtube-research-agent/backend` | `/youtube-research-agent/backend/railway.worker.toml` |
| `beat` | `/youtube-research-agent/backend` | `/youtube-research-agent/backend/railway.beat.toml` |
| `dashboard` | `/youtube-research-agent/dashboard` | `/youtube-research-agent/dashboard/railway.toml` |

The config file path must be the full path from the repository root. Railway
doesn't resolve it relative to the root directory.

The config files set up the rest:
- `api` runs `alembic upgrade head` as a pre-deploy step, listens on `$PORT`
  on every IPv4 and IPv6 address, and has a `/healthz` health check.
- `worker` runs with `--concurrency=1`, because there is one phone.
- `beat` runs the scheduler.

Keep `worker` and `beat` at **one replica**. Two schedulers would run every
job twice.

## 3. Variables

### Shared, for api, worker and beat

Add these under **Project Settings → Shared Variables**. Then, in each of
`api`, `worker` and `beat`, open **Variables** and add them as references
(`${{shared.NAME}}`), or paste them straight into each service.

| Variable | Value |
|---|---|
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}`. A `postgresql://` URL is converted to the psycopg driver automatically. |
| `REDIS_URL` | `${{Redis.REDIS_URL}}` |
| `ANTHROPIC_API_KEY` | your Claude API key |
| `YOUTUBE_API_KEY` | your YouTube Data API key |
| `API_AUTH_TOKEN` | a long random string (`openssl rand -hex 32`) |
| `TOKEN_ENCRYPTION_KEY` | another long random string (at least 32 characters). Don't change it later, or saved YouTube logins stop working. |
| `PUBLIC_DASHBOARD_URL` | `https://${{dashboard.RAILWAY_PUBLIC_DOMAIN}}` |
| `CORS_ORIGINS` | `["https://${{dashboard.RAILWAY_PUBLIC_DOMAIN}}"]` |
| `DEVICEFARM_API_KEY` / `DEVICEFARM_PHONE_ID` | recommended: each run starts the phone, connects, and stops it afterwards (see [DEVICEFARM.md](DEVICEFARM.md)). `DEVICEFARM_MAX_MINUTES` (default 30) caps each run's phone time. |
| `DEVICE_ADB_ADDRESS` | only without the two above: a fixed ADB `host:port` for a phone you keep running yourself |
| `DEVICE_ADB_LOGIN_COMMAND` | only if DeviceFarm gives you one |
| `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` | only for "Approve & post" (step 5) |

The other settings in `.env.example` (model, effort, region and so on) are
optional and work the same way.

### Dashboard only

| Variable | Value |
|---|---|
| `BACKEND_URL` | `http://api.railway.internal:8000` (the service name `api` plus `.railway.internal`). Also set `PORT=8000` on `api`. A `${{api.RAILWAY_PRIVATE_DOMAIN}}` reference can resolve empty if the dashboard deploys before the api does. |
| `API_AUTH_TOKEN` | `${{shared.API_AUTH_TOKEN}}` (it must match the API) |
| `DASHBOARD_USER` | your login name (default `admin`) |
| `DASHBOARD_PASSWORD` | a strong password |

On Railway the dashboard refuses to load until `DASHBOARD_PASSWORD` is set.
That way it is never left open by mistake. The browser asks for the user name
and password once.

Never commit keys to the repository. Set them only in Railway's variables.

## 4. Public URL

Open `dashboard` → **Settings → Networking → Generate Domain**. Don't give
`api`, `worker` or `beat` a public domain. Open the URL, sign in, create a
campaign, and press **Run now**.

## 5. Approve & post (optional)

In Google Cloud Console → your OAuth client, add this authorized redirect URI:

```
https://<your-dashboard-domain>/api/youtube/oauth/callback
```

Then click **Connect YouTube account** in the dashboard. Comments are still
only posted when you click **Approve & post** on a draft.

## 6. The phone

The worker connects to the DeviceFarm phone over ADB (TCP) from Railway.
Outbound connections are allowed, so nothing more is needed if DeviceFarm
gives you a public `host:port`. Check the dashboard's device status after the
first deploy. If the phone isn't reachable, discovery and analysis still run
on the YouTube API alone.

## Updating

Push to the branch Railway watches. Each service redeploys only when its own
folder changes. Migrations run automatically before the new API starts.

## Troubleshooting

- **Dashboard shows "Request failed (500)" and its logs say `Invalid URL ... base: 'http://:8000'`**:
  `BACKEND_URL` has an empty host. Set it to `http://api.railway.internal:8000`.
- **Dashboard shows "Backend unreachable"**: check `BACKEND_URL` and that
  `api` has `PORT=8000` set. The API listens on all IPv4 and IPv6 addresses,
  so it is reachable over Railway's private network.
- **API deploy fails at pre-deploy**: the migration failed. Read the
  deployment's pre-deploy logs and check `DATABASE_URL`.
- **401 from the API in dashboard logs**: `API_AUTH_TOKEN` is different on
  `dashboard` and `api`.
