# Cloudflare deployment

The hosted system of [spec 09](../../specs/09-cloudflare-deployment.md).

| Path | What it is |
|---|---|
| `webhook/` | The public Worker: checks GitHub's signature, starts a job |
| `worker/` | The private Worker: daily cron, the jobs Workflow, both kinds of container |
| `runner.Dockerfile` | The Python pipeline's container |
| `dev.compose.yaml` | The whole stack on your machine |
| `deploy.ps1`, `teardown.ps1`, `pause.ps1` | Operate the real thing |

## Run it locally

Needs Docker. It never touches a Cloudflare account. Create two git-ignored files with
throwaway values:

```ini
# worker/.env
DATABASE_URL=postgresql://guardian:local@host.docker.internal:5432/guardian
GEMINI_API_KEY=placeholder
GITHUB_APP_ID=1
GITHUB_PRIVATE_KEY=placeholder
```

```ini
# webhook/.env
GITHUB_WEBHOOK_SECRET=local-test-secret
```

```bash
docker compose -f deploy/cloudflare/dev.compose.yaml up --build
```

The webhook is on http://127.0.0.1:8787 and the worker on http://127.0.0.1:8788. To
start a poll now instead of waiting for the cron:

```bash
curl -X POST "http://127.0.0.1:8788/cdn-cgi/local/explorer/api/local/scheduled?worker=guardian-worker" \
  -H "content-type: application/json" -d '{"cron":"17 6 * * *"}'
```

Then `sh deploy/cloudflare/test-sandbox.sh` runs the sandbox tests in real containers.

Type checks and unit tests, from this folder: `npm ci`, `npm run types`, `npm run check`,
`npm test`.

## Deploy

You need a Cloudflare account on Workers Paid (containers are not on the free plan), a
Neon database, a Gemini API key and a registered
[GitHub App](../../docs/github-app-setup.md). Then, with Docker running:

1. `npm ci`
2. `npx cf auth login`
3. `.\deploy.ps1 -DryRun` builds everything and uploads nothing.
4. `.\deploy.ps1 -SetSecrets` asks for the secrets and deploys. Later deploys need no
   `-SetSecrets`.
5. Put the printed webhook URL in the GitHub App's settings, with the same secret.
6. In the Cloudflare dashboard, set a budget alert and an alert on failed `guardian-jobs`
   instances.

`.\pause.ps1 on` stops every write to GitHub within about a minute.
`npx cf observability tail` streams the logs. `.\teardown.ps1` removes the deployment and
keeps the stored data.
