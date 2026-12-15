# Swedeb API Operations Guide

## Purpose

Use this guide to build, deploy, verify, and roll back the Swedeb API. For now, images are built on the deploy server with the standalone build, and the checked-in Quadlets use that local image. The GitHub Actions workflows that publish images to GHCR are disabled and will be re-enabled later; the GHCR sections below describe them for that time. The release workflow is separate: it runs semantic-release and creates version tags, but builds no image.

## Table of Contents

- [Environments](#environments)
- [Branch Strategy](#branch-strategy)
- [Operational Assumptions and Invariants](#operational-assumptions-and-invariants)
- [Configuration and Secrets Model](#configuration-and-secrets-model)
- [Data Layout](#data-layout)
- [Build Artifacts](#build-artifacts)
- [Deployment Flow](#deployment-flow)
- [CI Pipeline Stages](#ci-pipeline-stages)
- [CD Trigger and Release Process](#cd-trigger-and-release-process)
- [Celery Worker Deployment](#celery-worker-deployment)
- [Post-Deployment Verification](#post-deployment-verification)
- [Rollback Procedure](#rollback-procedure)
- [Health Checks, Observability, and Alerting](#health-checks-observability-and-alerting)
- [Backup, Recovery, and Incident Basics](#backup-recovery-and-incident-basics)

## Environments

| Environment | Branch | Role | GHCR tags (when publishing is enabled) |
|---|---|---|---|
| Test | `test` | Not in use: not part of the promotion order, and its workflow is not active | `<version>-test`, `test`, `test-latest` |
| Staging | `staging` | Pre-production validation | `<version>-staging`, `staging` |
| Production | `main` | Live service and versioned releases | `<version>`, `<major>`, `<major>.<minor>`, `latest`, `production` |

These are registry tags. The standalone build and checked-in Quadlets default to the local tag `localhost/swedeb-api:staging`; its name does not identify which refs were built or which host is running it.

## Branch Strategy

Promote changes through `dev` → `staging` → `main`, each with a pull request from one branch into the next. `dev` is the integration branch. Merging into `staging` builds nothing while the GHCR workflows are disabled, and merging into `main` creates a version tag but no image; deploy by building on the host (see [Deployment Flow](#deployment-flow)) with `BACKEND_TAG` set to a branch or a `v<version>` tag and `EXPECT_COMMIT` set to its commit. Publishing an image does not update a host.

## Operational Assumptions and Invariants

- The API and three Celery workers should run the same image and use the same mounted configuration, corpus, and writable ticket cache. Redis stores ticket metadata and counters; workers write result files to the shared cache. The Redis container does not mount that cache.
- All five containers use the internal Podman network defined by [`swedeb-app.network`](../docker/quadlets/swedeb-app.network). Use the Redis network alias `redis`, not `localhost`, in container connection URLs.
- The [API Quadlet](../docker/quadlets/swedeb-app.container) maps `127.0.0.1:8198` on the host to port `8092` in the container. `SWEDEB_PORT` sets the listener, not the host binding. If you use the [nginx example](../docker/nginx/riksdagsdebatter.conf), update its upstream to match the installed `PublishPort`; the sample still uses `8098`.

## Configuration and Secrets Model

The API and workers read `SWEDEB_CONFIG_PATH` (fallback: `config/config.yml`). The Quadlets set it to `/app/config/config.yml`, mount the service user's `~/configuration/secrets/config.yml` there read-only, and pass in `~/configuration/secrets/.env`. `PYRIKSPROT_` environment variables can override YAML settings. Keep both host files and their credentials out of Git.

Use [the checked-in config](../config/config.yml) as a key reference, not as a drop-in for the Quadlet mounts:

- Set `development.celery_enabled: true` for the worker-backed deployment and keep `kwic.use_multiprocessing: true` for the dedicated KWIC worker. Set `fastapi.origins` for the deployed clients.
- The sample uses `redis://redis:6379/0` for `celery.broker_url`, `celery.result_backend`, and `cache.ticket_state_backend_url`. If the ticket-state URL is omitted with Celery enabled, it falls back to the result backend. An explicit Redis ticket-state URL creates a startup dependency even if Celery is off. Use the same `cache.ticket_state_prefix` across the API and workers, and distinct prefixes for deployments sharing Redis.
- The sample limits pending jobs to eight and ticket files to 2 GiB. Normal ticket expiry is 600 seconds with a 3600-second lifetime cap. Copying an archive retrieval link can extend retention beyond that cap (86400 seconds in the sample); allow disk space for retained downloads and treat the links as bearer credentials.

The registry build uses `GITHUB_TOKEN` by default, or `CWB_REGISTRY_TOKEN` when configured. The credential used by the build script must be able to pull the CWB base image and push to the destination package. Build-time frontend selection is separate from runtime configuration.

## Data Layout

| Quadlet mount | Container path | What to check |
|---|---|---|
| `~/data/v1.4.1` | `/data` (read-only) | `metadata.filename`, `cwb.registry_dir`, `cwb.corpus_name`, `dtm.folder` and `dtm.tag`, `speech.bootstrap_corpus_folder` |
| `swedeb-kwic-cache` named volume | `/tmp/swedeb-kwic-cache` (writable) | Matches `cache.root_dir` in the API and every worker; `archives/` shares the limit with result files |
| `/data/swedeb/container_data/www/riksdagen-records-pdf` | `/app/public/pdfs` (read-only, API only) | Host directory exists if keeping this bind mount |

Check that paths resolve **inside the container**, including the corpus directory named in the CWB registry. The sample config's `./data/...` paths do not match these mounts as written. Record `metadata.version` and `provenance.corpus_version` separately and keep the corresponding assets together.

## Build Artifacts

| Build path | What it produces |
|---|---|
| [Registry build script](../.github/scripts/build-and-push-image.sh) and [Dockerfile](../docker/Dockerfile) | Not used while the GHCR workflows are disabled. `ghcr.io/humlab-swedeb/swedeb-api` images. The build installs a wheel from `docker/wheels/` on the CWB base image and downloads the frontend at **build time**. The script does not pass `FRONTEND_VERSION`, so the Dockerfile selects `frontend-staging.tar.gz` from the `frontend-staging` release for all three workflows. |
| [Standalone Dockerfile](../docker/standalone/Dockerfile) and [`build-image`](../docker/standalone/build-image) | The current build path. A local Podman image. The build compiles CWB, builds the backend wheel and frontend SPA from separately selected Git refs, and bundles them into the image. No prebuilt CWB image, backend wheel, or frontend release tarball is needed. |
| [semantic-release](../.releaserc.yml) | A release commit (version in `pyproject.toml`, `uv.lock` and `api_swedeb/__init__.py`, plus `CHANGELOG.md`), a `v<version>` Git tag on that commit and a GitHub release with notes. It attaches no wheel. Runs only in the release workflow. |

Both images bundle the frontend under `/app/public`. The `.frontend_version` marker records `FRONTEND_VERSION` for the registry build and the frontend branch or tag for the standalone build; it is not a commit SHA.

## Deployment Flow

### Standalone image with rootless Quadlets

Run these steps as the service user, from the host directory containing the [standalone Makefile](../docker/standalone/Makefile) and `build-image`.

1. Provide build settings in `../configuration/secrets/.env` or, if that file is absent, `.env` next to `build-image` (see [`.env.example`](../docker/standalone/.env.example)). The script requires one of these files. `BACKEND_TAG` and `FRONTEND_TAG` default to `staging` and can be set independently. Nonempty environment or Make command-line settings take precedence. Use `make deploy-info` to preview both Git commits. Record both commits from the build output; `EXPECT_COMMIT` checks only the backend.
2. To update the units, run `make fetch-quadlet`, review the files under `~/configuration/quadlets`, and preserve host-specific values. Commit changes there if the host uses a config repository, then run `make quadlet-install`. This copies the files into `~/.config/containers/systemd` and reloads the user manager without restarting services. `SOURCE_REF` (default `staging`) selects the source for `make fetch` and the Quadlet fetch and diff; it does not select the build refs.
3. Keep `DEPLOY_IMAGE` and `DEPLOY_TAG` aligned with `Image=` in the API and worker units. For an existing deployment with a known-good image still at that tag, set `BACKEND_SHA` to the approved backend commit (the head of `BACKEND_TAG`, normally `staging`), download the current build and deploy tooling, and deploy:

   ```bash
   make fetch
   make deploy EXPECT_COMMIT="${BACKEND_SHA:?set BACKEND_SHA to the approved backend commit}"
   ```

   The deploy compares installed units with `SOURCE_REF`, backs up the current tag, builds the candidate, checks for active work, restarts the API and workers (not Redis), and verifies the result. Missing units or substantive differences stop the deploy. If differences are intentional, review them and run the remaining targets in order: `backup`, `deploy-image`, `check-idle`, `restart`, `verify`. For a first install with no image to back up, install the units, run `systemctl --user start redis.service`, and follow the same sequence without `backup`.
4. If the build succeeded but `check-idle` stopped the rollout, leave the rollback tag intact. Once the candidate tag is confirmed and the workers are idle, continue with `make check-idle && make restart && make verify` using the same settings. Rerunning `make deploy` would back up the candidate instead of the previous image.

### GHCR image on an existing registry-backed host

Not available while the GHCR workflows are disabled; no new registry images are published.

[`manage-target`](../manage-target) supports `staging` and `production`, not `test`. Use `./manage-target staging deploy` for the `staging` tag or `./manage-target production deploy --image-tag <version>` with a pinned production tag. The helper pulls from GHCR and reinstalls the existing deployment through the host's `manage-quadlet`; it does not edit `Image=` or ship config and unit files. Select the matching tag in the host units first. Pulling from GHCR will not update the local image used by the checked-in Quadlets.

The remote helpers read `~/.vault/.swedeb-<environment>.env` (mode `0600`). Use [`push-files`](../push-files) to stage reviewed config or unit files separately; its destination is relative to `/srv/<deploy-service-user>`. Check the mounts and paths before activating a new config.

## CI Pipeline Stages

The image workflows are currently off: [staging](../.github/workflows/staging.yml) and [release](../.github/workflows/release.yml) are disabled in GitHub and will be re-enabled when GHCR publishing resumes, and GitHub has no workflow registered for [test](../.github/workflows/test.yml). The active workflows are the AI instruction check and Copilot code review. When enabled, the test and staging workflows check out the selected ref, set up Python 3.13 and `uv`, and build and push the environment tags. A supplied `version` changes the tag label, not the source checkout. Neither workflow runs the application test suite or restarts services on a target host.

## CD Trigger and Release Process

The [release workflow](../.github/workflows/release.yml) runs on pushes to `main` and can be dispatched manually. It checks out full history, installs the Node and Python tooling, and runs semantic-release. semantic-release uses Conventional Commits to determine the next version, writes it with [`sync-version.sh`](../.github/scripts/sync-version.sh), commits it with `CHANGELOG.md`, tags that commit `v<version>` and publishes the GitHub release. Building the tag therefore yields the released version. The workflow builds and pushes no image.

Merge `main` back into `dev` after each release so the version and changelog do not drift. The workflow needs permission to push the release commit and tag to `main`; if branch protection blocks it, the run fails after versioning.

When the staging workflow is enabled, a push to `staging` triggers it, and it can also be dispatched manually.

[`build-wheel.sh`](../.github/scripts/build-wheel.sh) builds a wheel but is not part of the release. Restoring GHCR publishing needs a new image step in the release workflow. The registry build script builds its own wheel, so no release asset is required.

## Celery Worker Deployment

| User service | Queue | Work |
|---|---|---|
| `celery-worker.service` | `celery` | Speeches, word-trend speeches, and queued archive work; concurrency 4 |
| `multiprocessing-worker.service` | `multiprocessing` | KWIC; one ticket at a time with its own shard pool |
| `ngrams-worker.service` | `ngrams` | N-grams; one ticket at a time with its own shard pool |

Keep the `celery.*_queue` settings aligned with the units' `--queues=` flags. Install both pool workers before serving their ticket routes. The API and workers start after Redis and are tied to its unit lifecycle. Let Quadlet generate the network dependency from `Network=swedeb-app.network`.

Before restarting, use `make status` and `make check-idle`. The idle check looks for `pending` and `partial` tickets in Redis, waiting work in the pool queues, and live shard children. Match its `TICKET_STATE_PREFIX` to the runtime config; the check assumes ticket state is in DB 0 of the configured Redis container. Empty queues alone do not mean workers are idle. If a running task is interrupted after acknowledgement, it is not replayed; its ticket can remain pending or partial until it expires.

### Stuck worker

Capture evidence before restarting. Run [`capture_stuck_worker.sh`](../scripts/capture_stuck_worker.sh) as the service user (`make fetch` can download it alongside the standalone tooling):

```bash
WORKER_CONTAINER=swedeb-ngrams-worker QUEUES="ngrams multiprocessing celery" ./capture_stuck_worker.sh
```

The script writes logs, process trees, and Redis queue lengths to `~/stuck-worker-<timestamp>/`. It can also collect kernel OOM logs and `py-spy` traces when the required privileges and tools are available. Review the capture, then restart the affected user service if needed.

## Post-Deployment Verification

1. For a standalone rollout, `make verify` compares the API and worker image IDs with the deployment tag, polls `/v1/metadata/start_year`, and checks that both pool workers have an init process as PID 1. Set `API_URL` if the host binding differs from `http://127.0.0.1:8198`. Missing `ready.` lines in the pool workers' journals are warnings, not failures.
2. Check Redis with `podman exec swedeb-redis redis-cli ping` and look for `ready.` in all three worker journals. Verify `/docs` and the frontend at `/` through the target URL. Check `/app/public/.frontend_version` in the API container against the expected build.
3. Submit small ticketed KWIC, N-gram, and speeches queries to exercise all three queues. Poll until ready and retrieve a page. Prepare a small bulk archive, poll the returned `retrieval_url`, and append `/download` to fetch the ready file. Use `/docs` and the [smoke-test checklist](./checklists/SMOKE_TEST_CHECKLIST.md) for requests.

## Rollback Procedure

On the standalone host, `make backup` tags the image at `DEPLOY_IMAGE:DEPLOY_TAG` as `previous` (the default `ROLLBACK_TAG`) and `pre-<timestamp>`. Use the same deployment settings and confirm the selected rollback tag is the intended image:

```bash
make check-idle && make rollback
```

`make rollback` retags the saved image, restarts the API and workers, and runs `make verify`. It has no idle check of its own and restores neither config, Quadlets, nor data. Check those for compatibility and repeat the smoke tests. Registry-backed rollback procedure: `TBD`.

## Health Checks, Observability, and Alerting

The images have no container `HEALTHCHECK`, and the API defines no dedicated `/health` endpoint. Use the metadata probe and representative queries. The entrypoint warns if the frontend marker is missing and exits if `/app/public/index.html` is missing.

Start with `make status`, `podman logs`, or `journalctl --user -u <service>`. Monitor queue depth, task errors, worker memory, and ticket-cache disk usage. Keep the worker journals long enough to investigate incidents. Alert thresholds, routing, and escalation: `TBD`.

The API and query workers log a JSON payload with `"event": "query_cost"` for KWIC and N-gram outcomes. Keep these records under the existing service-log access and retention policy. To group repeated queries, set the same high-entropy secret in `observability.query_cost_fingerprint_key` in the API and worker deployment config. The fingerprint covers the normalized request and filters; without the key it is `null`. These records never contain raw search terms or filter values.

The DTM estimate is approximate and is only attempted for single alphabetic terms. Actual hits count CQP matches before aggregation or output limits; result rows and bytes describe the final artifact. Shard time is measured in the child, and process count is the number of available shard worker slots (one for a single-process query). Missing measurements are `null`; a failure partway through may have no complete match count. Pending-capacity rejections are logged without a ticket ID. These are service logs, not an audit trail: a worker killed before it can log or a job that never reaches a worker may leave no terminal record.

## Backup, Recovery, and Incident Basics

Redis uses append-only persistence on `redis_data` to survive restarts. That volume and the ticket cache contain transient job state, not the authoritative corpus. The standalone image backup is a local tag, not a backup of data or configuration. Backup schedules, restore sources, and recovery validation: `TBD`.

## Related Resources

- [Quadlet units](../docker/quadlets/) and [standalone build and deploy tooling](../docker/standalone/)
- [Release and deployment runbook](./RELEASE_RUNBOOK.md): step-by-step release of the backend and frontend and rollout on the standalone host
- [Smoke-test checklist](./checklists/SMOKE_TEST_CHECKLIST.md) and [developer guide](./DEVELOPMENT.md)
