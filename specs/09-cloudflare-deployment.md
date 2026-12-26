# Spec 09 — Cloudflare deployment
Status: Draft · Phase: 6 · PRD v3 ref: §7 (threat model), §8 (architecture) · Depends on: 00-foundation, 06-verification, 07-github-integration

## Goal
Run the pipeline hosted on Cloudflare with the same code that runs locally: a small
public webhook, a durable job per piece of work, one runner container, and separate
sandbox containers for repo code. Deployment is scripted and the cloud-specific threats
are closed.

This replaces the Google Cloud design (see the decision of 2026-12-26). Requirement IDs
are unchanged, so earlier references still point at the same subject.

## User stories
- As the developer, I can deploy or tear down the whole system with one script so that
  the demo is repeatable.
- As the developer, I am alerted before the project costs more than I planned.
- As a repo owner, I want the service's credentials out of reach of the code it runs
  from my repo.

## Requirements
| ID | Requirement |
|---|---|
| F9.1 | **Webhook Worker** (`guardian-webhook`): verifies the signature, starts one `event` job per installation event, and returns. It passes on only the payload fields the pipeline reads. It has no database access |
| F9.2 | **Jobs** are instances of the Workflow `guardian-jobs`, one per job, carrying the three job types (`poll`, `run`, `event`). A job gets three attempts, then ends as an errored instance, which stays visible with its reason |
| F9.3 | **Runner container:** the Python pipeline behind a small job service, one instance, one job at a time. **Sandbox containers:** one per environment, separate from the runner |
| F9.4 | The Workflow submits a job, then polls its status in short steps, so a run may take longer than any single request may. A job that never ends is stopped after 90 minutes |
| F9.5 | Redelivery is safe: the job ID is the Workflow instance ID, so a repeated delivery starts nothing. A retried run finds its own open PR by its run key (repo, target, head SHA) instead of opening another, and an event queues its catch-up runs before it commits |
| F9.6 | **Neon Postgres** holds all tables, over TLS. The runner applies migrations when it starts |
| F9.7 | **R2** implements the `BlobStore` interface (F0.7) |
| F9.8 | **Worker secrets** hold the GitHub App private key, webhook secret, database URL and Gemini key. Nothing secret is in an image or the repo |
| F9.9 | **Gemini** implements the LLM client (F0.6) with an API key |
| F9.10 | **Two Workers, split by privilege.** The webhook holds only its own secret and can call one method, `enqueueEvent`. The runner container holds no Cloudflare credentials: it reaches R2, KV, jobs and sandboxes through private hostnames the worker answers |
| F9.11 | **Sandbox isolation:** a sandbox container gets no secrets and no Internet access. While it installs, it can read from PyPI and nothing else; that closes before any check runs. The metadata address is unreachable in both phases |
| F9.12 | The worker has no public address. Only the webhook does |
| F9.13 | `deploy/cloudflare/` holds the scripts that create every resource and deploy both Workers, and a teardown script |
| F9.14 | Logs go to Workers Logs as structured JSON with the run ID. An alert fires on failed jobs |
| F9.15 | A budget alert is set on the account |
| F9.16 | The runner starts on demand and stops after 15 idle minutes. If it is replaced during a job, the job is submitted again |
| F9.17 | A **Cron Trigger** starts one `poll` job a day. Its ID is the scheduled minute, so a repeated trigger is the same job |
| F9.18 | Fan-out happens in the runner: a `poll` job starts one `run` job per active repo for each change that passes the gate |
| F9.19 | **Pause switch:** the pause flag (F0.12) is a KV value that can be flipped without a deploy. While set, the runner still polls and records, and writes nothing to GitHub. If the flag cannot be read, the runner behaves as paused |

## Acceptance criteria
Checked locally on 2026-12-26 with `dev.compose.yaml`:
- [x] GIVEN the cron fires, THEN a `poll` job reaches the runner, the sources are checked, and rows and blobs are stored.
- [x] GIVEN the same webhook delivered twice, THEN one job. GIVEN a wrong signature, THEN 401 and no job.
- [x] GIVEN a job that fails every attempt, THEN it ends as an errored instance after three.
- [x] GIVEN the runner is killed during a job, THEN a new one starts and the job completes.
- [x] GIVEN the pause flag is set, THEN the runner reads it as paused within about a minute.
- [x] GIVEN a sandbox container, THEN PyPI is reachable during install, `example.com` and 169.254.169.254 are not, nothing is reachable during checks, and its environment holds no secrets.
- [x] GIVEN the runner image, THEN it contains only the `guardian` package and its dependencies.

Need a real deployment:
- [ ] GIVEN an empty Cloudflare account, WHEN the deploy script runs, THEN all resources exist and the health check passes.
- [ ] GIVEN a release that affects a test repo with the App installed, THEN a draft upgrade PR is opened with no manual step after the poll.
- [ ] GIVEN the pause switch is set, THEN a run completes and records `paused`, and GitHub shows no new PR or issue.
- [ ] GIVEN the deployed sandbox, THEN the network canaries above pass there too.
- [ ] GIVEN a run that takes longer than 15 minutes, THEN it finishes and is not started twice.
- [ ] GIVEN a failed job, THEN the alert fires. A budget alert is visible in the account's billing settings.

## Technical notes
- **Why Workflows and not Queues:** a queue consumer may run for 15 minutes, and one
  verification can need longer (two installs of up to 15 minutes, plus checks). A
  Workflow has no such limit and records why a job failed.
- **Why separate sandbox containers:** the GCP plan ran Docker beside the worker on one
  VM, so repo code shared a machine with the secrets. Here it does not.
- One environment is one container. A pin change gets a new one; a patch without a pin
  change reuses the base's, as the local sandbox does.
- `guardian/sandbox/runner.py` and its Dockerfile are shared with the local sandbox, and
  both pass the same test file (`tests/test_sandbox.py`).
- Local development is unchanged: SQLite, local blob directory, in-process queue, local
  Docker. Cloudflare's own dev server cannot run containers on Windows, so
  `dev.compose.yaml` runs the hosted stack in Linux containers.

## Known limits
- The container scheduling policy used here (`durable_object`) is in public beta.
- On a deployed container, a non-root user keeps root's Linux capabilities. Isolation
  there rests on the separate container and its closed network, not on the user ID. The
  local Docker sandbox keeps its stricter settings.
- GitHub does not resend a failed webhook by itself. If a job cannot be started, the
  webhook answers 503 and the delivery can be resent from the App's settings.
- A retried run repeats its model calls, so a job can cost up to three times the per-run
  cap.
- Neon is a second vendor, outside Cloudflare.

## Test plan
- Unit: `tests/test_cloud.py` (adapters, job service, sandbox client) and
  `deploy/cloudflare/*/test` (signature, retries, gateways, PyPI rule).
- Local end to end: `dev.compose.yaml`, then `test-sandbox.sh` for the sandbox suite and
  canaries in real containers.
- After a deploy: health check, one cron run, the canaries, one webhook redelivery.

## Out of scope
- More than one runner, or high availability.
- Multi-tenant concerns, billing, a dashboard.
- CI/CD beyond a manual deploy script.

## Open questions / decisions
- 2026-12-26: hosting moves from Google Cloud to Cloudflare, before anything was
  deployed. Neon Postgres was chosen over D1 (the data layer relies on multi-statement
  transactions) and over SQLite backed up to R2 (a hard stop could lose writes).
- 2026-12-26: the LLM stays Gemini with an API key, in place of Vertex AI. The cost is
  one more stored secret.
- 2026-12-26: a poll in which every source failed, a run whose source failed, and a
  refused delivery now count as failed jobs and are retried. Before, they were recorded
  and waited for the next release.
- 2026-11-13 (v3): the schedule, worker-side fan-out and the pause switch added. The
  webhook service carries installation events, not bump-PR events. Moved to Phase 6.
- 2026-11-13: new spec; settles the v1 open question "hosted or local-only".
