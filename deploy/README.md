# Self-hosting hiwkaw

The API, Taskiq worker, outbox dispatcher, Redis, and MongoDB run on the owner's Oracle Cloud VPS (`master.tail4cbd9.ts.net`, Ubuntu, aarch64, Docker 29, Compose v5). The VPS is reachable only over Tailscale. Public HTTP arrives through the existing Cloudflare Tunnel to `127.0.0.1:8000`. The Next.js app stays on Vercel.

Nothing in this stack listens on a public interface. The backend is published only as `127.0.0.1:8000` on the host. MongoDB and Redis are not published. Prometheus, Grafana, and Alertmanager are off unless the `monitoring` Compose profile is started, and Grafana stays bound to `127.0.0.1` unless `GRAFANA_BIND_ADDRESS` is set to a Tailscale address.

Do not commit `.env`, key files, dumps, or tokens. The examples in this directory are placeholders.

## One-time VPS setup

1. Create a deploy user and let it run Docker:

   ```bash
   sudo adduser --disabled-password deploy
   sudo usermod -aG docker deploy
   ```

2. As that user, create the app directory and a private env file:

   ```bash
   mkdir -m 700 ~/hiwkaw
   touch ~/hiwkaw/.env
   chmod 600 ~/hiwkaw/.env
   ```

   Copy `compose.prod.yaml` into `~/hiwkaw/` once. Later deploys copy it again. Continuous deployment reads and rewrites `BACKEND_IMAGE` in `~/hiwkaw/.env` and does not replace the rest of the file.

3. Put the variables below in `~/hiwkaw/.env`. Compose uses the file for interpolation, and the backend, worker, and dispatcher load the same file. `MONGODB_URI` must use the same username and password as `MONGO_INITDB_ROOT_*`, the hostname `mongo`, `authSource=admin`, and `replicaSet=rs0`. Percent-encode the password in the URI. Use a long password made of letters and digits so the Mongo healthcheck does not need shell escaping.

4. Install the CI public key in `~deploy/.ssh/authorized_keys`. SSH is only reached through Tailscale. Do not open port 22 or 8000 on the public NIC.

5. Leave the Cloudflare Tunnel pointed at `http://127.0.0.1:8000`. Do not change DNS or the Vercel project from this repository.

6. If the GHCR package is private, the deploy job logs in with the workflow's short-lived `GITHUB_TOKEN` before `docker compose pull`. No long-lived registry token is stored in git.

Start the stack by hand with:

```bash
cd ~/hiwkaw
docker compose --file compose.prod.yaml up -d
curl -fsS http://127.0.0.1:8000/api/v1/health/live
```

The first MongoDB start creates a keyfile on the `mongo-key` volume and the healthcheck initiates replica set `rs0`. Both steps are safe to repeat.

### Required environment variable names

Always set these. Values stay in `~/hiwkaw/.env` only.

| Name | Used by |
| --- | --- |
| `MONGO_INITDB_ROOT_USERNAME` | MongoDB init and healthcheck |
| `MONGO_INITDB_ROOT_PASSWORD` | MongoDB init and healthcheck |
| `MONGODB_URI` | backend, worker, dispatcher |
| `BACKEND_IMAGE` | Compose. CD overwrites this with `ghcr.io/<owner>/<repo>-backend@sha256:<digest>` |
| `APP_ENV` | application (`production`) |
| `JWT_SECRET` | application |
| `JWT_ISSUER` | application |
| `JWT_AUDIENCE` | application |
| `FRONTEND_URL` | application |
| `BACKEND_URL` | application |
| `CORS_ORIGINS` | application |
| `COOKIE_SECURE` | application (`true`) |
| `REDIS_URL` | application (`redis://redis:6379/0`) |
| `METRICS_AUTH_TOKEN` | application, required while metrics are enabled in production |

Set the LINE names when `LINE_ENABLED=true`: `LINE_CHANNEL_SECRET`, `LINE_CHANNEL_ACCESS_TOKEN`, `LINE_LOGIN_CHANNEL_ID`, `LINE_LOGIN_CHANNEL_SECRET`, `LINE_REDIRECT_URI`.

Set `LLM_API_KEY` when `LLM_ENABLED=true`.

`deploy/backend.env.example` lists the remaining optional application knobs. Do not copy that file over a populated `.env`.

### Monitoring profile

Default `docker compose up` does not start Prometheus, Grafana, or Alertmanager. To start them:

```bash
docker compose --file compose.prod.yaml --profile monitoring up -d
```

That profile also needs `GRAFANA_ADMIN_PASSWORD`, `ALERTMANAGER_WEBHOOK_URL`, and `METRICS_TOKEN_FILE`. The token file contains the same value as `METRICS_AUTH_TOKEN`, mode `600`, and is not committed. Keep `GRAFANA_BIND_ADDRESS` on `127.0.0.1` or a Tailscale address.

## Backup and restore

Stop writers before a restore so the API, worker, and dispatcher are not inserting during `mongorestore`. Dumps contain customer data. Write them outside the repo, mode `600`.

Backup into a host directory. The MongoDB password stays inside the container:

```bash
mkdir -m 700 ~/hiwkaw-backups
cd ~/hiwkaw
docker compose --file compose.prod.yaml exec -T mongo \
  bash -lc 'mongodump --username "$MONGO_INITDB_ROOT_USERNAME" --password "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin --archive --gzip' \
  > ~/hiwkaw-backups/hiwkaw-$(date -u +%Y%m%dT%H%M%SZ).archive.gz
chmod 600 ~/hiwkaw-backups/*.archive.gz
```

Restore that archive into the replica set:

```bash
cd ~/hiwkaw
docker compose --file compose.prod.yaml stop backend worker dispatcher
docker compose --file compose.prod.yaml exec -T mongo \
  bash -lc 'mongorestore --username "$MONGO_INITDB_ROOT_USERNAME" --password "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin --archive --gzip --drop' \
  < ~/hiwkaw-backups/hiwkaw-YYYYmmddTHHMMSSZ.archive.gz
docker compose --file compose.prod.yaml up -d
```

`--drop` replaces existing collections. Omit it when the volume is empty.

Import an existing Atlas dump the same way. Produce one archive from a trusted machine that can still reach Atlas, then copy only that file to the VPS:

```bash
mongodump --uri "<atlas-uri>" --archive=atlas.archive.gz --gzip
```

Copy `atlas.archive.gz` to the VPS with `scp` over Tailscale, then run the `mongorestore` command above with that file instead of the local backup. A directory-style `mongodump` can be copied into the container and restored with `--dir` instead of `--archive`. Do not print the Atlas URI.

## Rollback

Each successful deploy writes the previously running image reference to `~/hiwkaw/previous-backend-digest` before it changes `.env`. Roll back by pinning that reference and recreating the containers:

```bash
cd ~/hiwkaw
previous="$(cat previous-backend-digest)"
umask 077
tmp="$(mktemp)"
grep -v -E '^BACKEND_IMAGE=' .env > "$tmp"
printf 'BACKEND_IMAGE=%s\n' "$previous" >> "$tmp"
chmod 600 "$tmp"
mv "$tmp" .env
docker compose --file compose.prod.yaml pull
docker compose --file compose.prod.yaml up -d
curl -fsS http://127.0.0.1:8000/api/v1/health/live
```

The value looks like `ghcr.io/siripat01/food-ordering-project-school-backend@sha256:<digest>`. The first deploy may record a placeholder if nothing was running yet.

## Continuous deployment

A successful push to `main` on `siripat01/Food-ordering-project-school` runs `.github/workflows/deploy.yml` after CI publishes the image. Pull requests, tags, manual runs, and forks do not deploy. The workflow file that runs is the one on `main`, and the job uses the GitHub Environment `production`, so required reviewers on that environment can gate the SSH step.

The job joins the tailnet with `tailscale/github-action`, copies `compose.prod.yaml` to `~/hiwkaw/`, logs in to GHCR, writes the previous image reference, pins `BACKEND_IMAGE` to the digest just published, runs `docker compose pull` and `docker compose up -d`, then retries `curl -fsS http://127.0.0.1:8000/api/v1/health/live`. A failed health check fails the job.

### GitHub Environment `production` secrets

Create the environment and store these secrets there (not in the repository and not in a pull request):

| Secret | Value |
| --- | --- |
| `TS_OAUTH_CLIENT_ID` | Tailscale OAuth client id. The client needs the Auth Keys write scope and must be allowed to assign `tag:ci`. |
| `TS_OAUTH_SECRET` | That OAuth client's secret. |
| `DEPLOY_HOST` | `master.tail4cbd9.ts.net` |
| `DEPLOY_USER` | `deploy` |
| `DEPLOY_SSH_KEY` | Private key authorized for `DEPLOY_USER`. |
| `DEPLOY_KNOWN_HOSTS` | One pinned line from `ssh-keyscan -t ed25519 master.tail4cbd9.ts.net`, run from a machine already on the tailnet. |

`GITHUB_TOKEN` is provided by Actions. The deploy job's token only has `contents: read`, `actions: read`, and `packages: read`, which is enough to download the image-reference artifact and pull the package.

### Tailscale ACL

Create `tag:ci` and allow that tag to open SSH on the VPS only. Replace `100.x.y.z` with the Tailscale address of `master.tail4cbd9.ts.net`.

```json
{
  "tagOwners": {
    "tag:ci": ["autogroup:admin"]
  },
  "hosts": {
    "hiwkaw-vps": "100.x.y.z"
  },
  "acls": [
    {
      "action": "accept",
      "src": ["tag:ci"],
      "dst": ["hiwkaw-vps:22"]
    }
  ]
}
```

If the VPS itself is a tagged node, `dst` can be that tag on port 22 instead of the `hosts` entry. Do not grant `tag:ci` any other port. The OAuth client used by GitHub must list `tag:ci` so the ephemeral CI node is allowed to wear it.
