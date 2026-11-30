# Comprehensive Operations Guide

## Purpose

This guide documents how the Swedeb API is operated across deployed environments. It focuses on runtime configuration, versioned data dependencies, build artifacts, CI/CD behavior, deployment flow, verification, and operational maintenance.

It is not the primary guide for local development, contributor workflow, or unit-test practice. Those topics belong in [DEVELOPMENT.md](./DEVELOPMENT.md).

## Table of Contents

- [Comprehensive Operations Guide](#comprehensive-operations-guide)
  - [Purpose](#purpose)
  - [Table of Contents](#table-of-contents)
  - [Environments](#environments)
  - [Branch Strategy](#branch-strategy)
  - [Operational Assumptions and Invariants](#operational-assumptions-and-invariants)
  - [Configuration and Secrets Model](#configuration-and-secrets-model)
    - [Runtime configuration](#runtime-configuration)
      - [Key configuration sections](#key-configuration-sections)
    - [Runtime environment variables](#runtime-environment-variables)
    - [Secrets and credentials](#secrets-and-credentials)
    - [Build-time versus runtime configuration](#build-time-versus-runtime-configuration)
  - [Data Layout](#data-layout)
  - [Build Artifacts](#build-artifacts)
  - [Deployment Flow](#deployment-flow)
  - [CI Pipeline Stages](#ci-pipeline-stages)
    - [Test and staging workflows](#test-and-staging-workflows)
    - [Production workflow](#production-workflow)
  - [CD Trigger and Release Process](#cd-trigger-and-release-process)
    - [Hotfix and emergency release notes](#hotfix-and-emergency-release-notes)
  - [Celery Worker Deployment](#celery-worker-deployment)
    - [Stuck worker](#stuck-worker)
  - [Post-Deployment Verification](#post-deployment-verification)
  - [Rollback Procedure](#rollback-procedure)
  - [Health Checks, Observability, and Alerting](#health-checks-observability-and-alerting)
  - [Backup, Recovery, and Incident Basics](#backup-recovery-and-incident-basics)
  - [Related Resources](#related-resources)

## Environments

Swedeb API uses a four-branch promotion model, but only three branches correspond to deployed environments.

## Branch Strategy

This project uses a **four-branch workflow** for controlled progression through environments:

```
┌─────────────────────────────────────────────────────────────────┐
│                     BRANCH WORKFLOW STRATEGY                    │
└─────────────────────────────────────────────────────────────────┘

    Feature Branches
         │
         │ PR
         ▼
    ┌─────────┐
    │   dev   │ ← Integration branch (NO auto-builds)
    └────┬────┘
         │ PR
         ▼
    ┌─────────┐
    │  test   │ ← Test environment
    └────┬────┘
         │ PR
         ▼
    ┌─────────┐
    │ staging │ ← Staging/pre-production testing
    └────┬────┘
         │ PR
         ▼
    ┌─────────┐
    │  main   │ ← Production releases (semantic versioning)
    └─────────┘
```

| Scope       | Branch    | Build trigger                    | Primary image tags                                        | Operational role                                                   |
|-------------|-----------|----------------------------------|-----------------------------------------------------------|--------------------------------------------------------------------|
| Integration | `dev`     | None                             | N/A                                                       | Integration branch only; not an automatically deployed environment |
| Test        | `test`    | Push or manual workflow dispatch | `{version}-test`, `test`, `test-latest`                   | QA and integration validation                                      |
| Staging     | `staging` | Push or manual workflow dispatch | `{version}-staging`, `staging`                            | Pre-production validation                                          |
| Production  | `main`    | Push or manual workflow dispatch | `{version}`, `{major}`, `{minor}`, `latest`, `production` | Release and live service                                           |

Operationally, `test`, `staging`, and `production` are the environments that matter. `dev` remains part of the promotion path, but it is not a deployment target in the current workflow.

## Operational Assumptions and Invariants

- The current source of truth for release/build behavior is `.github/workflows/`, `.github/scripts/`, `docker/`, and mounted runtime configuration.
- The primary delivery artifact is a container image published to `ghcr.io/humlab-swedeb/swedeb-api`.
- The repository currently targets Podman/Quadlet-style runtime deployment, with Compose files and Docker utilities available as supporting material rather than the primary runbook.
- Only `test`, `staging`, and `main` trigger CI/CD builds in the current workflow.
- Production operations should pin a specific backend image tag. Floating production tags such as `latest` should not be treated as the default operational choice.
- Frontend assets are currently baked into the container image at build time through the Docker build argument `FRONTEND_VERSION`. The runtime image is expected to contain `/app/public/index.html` and `/app/public/.frontend_version`.
- The current shared build script does not pass `FRONTEND_VERSION` to `docker build`. Unless another build path overrides it, the Dockerfile default applies.
- Runtime paths inside the container must match the mounted configuration file. If host mounts or directory layouts change, the mounted `config.yml` must change with them.
- In production, Redis and the Celery worker container must share the same `cache.root_dir` volume as the API container so that ticket artifacts written by the worker are readable by the API.

## Configuration and Secrets Model

### Runtime configuration

At application startup, the API reads configuration from `SWEDEB_CONFIG_PATH`, defaulting to `config/config.yml` if the variable is not set.

The checked-in `config/config.yml` defines the main runtime settings, including:

- metadata version and metadata database path
- CWB registry directory and corpus name
- DTM and tagged-frame folders
- bootstrap speech corpus location
- cache settings
- FastAPI allowed origins

In deployed environments, the supported pattern is to mount a configuration file into the container and point `SWEDEB_CONFIG_PATH` at that file. The example Quadlet file under [docker/app.container](../docker/app.container) mounts a read-only `config.yml` into `/app/config/config.yml`.

#### Key configuration sections

The `config.yml` structure includes the following operational sections:

**`metadata`** - Corpus metadata configuration
- `version` - Metadata schema version (e.g., `v1.1.3`)
- `database.folder` - Path to metadata database directory
- `database.name` - SQLite database filename

**`cwb`** - IMS Open Corpus Workbench configuration
- `registry_dir` - CWB registry directory path
- `corpus_name` - Target corpus name for KWIC queries

**`corpus`** - Corpus data locations
- `version` - Corpus version tag (e.g., `v1.4.1`)
- `dtm.folder` - Document-term matrix data directory
- `tagged_frames.folder` - Tagged frame input data
- `bootstrap_corpus_folder` - Prebuilt speech corpus location

**`cache`** - Shared ticket-based paging and export configuration for the async ticketed endpoints
- `result_ttl_seconds` - Sliding ticket TTL; the expiry window resets on each page or archive access (default: `600`)
- `max_absolute_lifetime_seconds` - Hard cap on total ticket lifetime from creation, regardless of access activity; expiry from `touch_ticket` is clamped to `created_at + max_absolute_lifetime_seconds` (default: `3600`)
- `copied_retrieval_url_ttl_seconds` - Retention window applied when a frontend copy-link action calls `POST /v1/downloads/{archive_ticket_id}/copy-link`; this can extend archive and source tickets beyond `max_absolute_lifetime_seconds` so copied retrieval links remain usable (default: `86400`)
- `cleanup_interval_seconds` - Frequency of automatic cleanup (default: `60`)
- `max_artifact_bytes` - Maximum total storage for all ticket artifacts in bytes (default: `2147483648` = 2GB)
- `max_pending_jobs` - Maximum concurrent pending tickets (default: `2`)
- `root_dir` - Filesystem path for ticket artifact storage (e.g., `/tmp/swedeb-kwic-cache`)
- `max_page_size` - Maximum page size for paginated results (default: `200`)
- `artifact_cache_max_entries` - Maximum number of ticket results the API keeps in memory (default: `16`)
- `artifact_cache_max_bytes` - Maximum total memory for those cached results; the oldest are dropped first, and a result larger than the limit is not cached and is read from disk on each page request (default: `4294967296` = 4 GiB)
- `ticket_poll_retry_after_seconds` - `Retry-After` hint returned on pending ticket responses so clients back off instead of polling constantly
- `ticket_state_backend_url` - Shared backend used for ticket metadata and counters; production should point this at the same Redis deployment used by the workers
- `ticket_state_prefix` - Key prefix for shared ticket metadata; use a deployment-specific namespace when multiple environments share one Redis server

**`cache`** - Bulk archive generation
- Archive artifacts are stored under `cache.root_dir/archives/` as either `<archive_ticket_id>.jsonl.gz` or `<archive_ticket_id>.zip`, depending on the `archive_format` query parameter
- Archive artifacts share the same `max_artifact_bytes` capacity pool and normal `result_ttl_seconds` TTL as feather result artifacts unless a retrieval link has been copied; copied links use `copied_retrieval_url_ttl_seconds`, and retained tickets are skipped by capacity eviction until that retention window has passed
- Tune `copied_retrieval_url_ttl_seconds` and `max_artifact_bytes` together to accommodate the expected retained artifact sizes
- Prepare responses (`POST .../archive/{ticket_id}`) include a `retrieval_url` of the form `{base_url}/download/{archive_ticket_id}` and an `expires_at` timestamp; these let users or external tools poll or retrieve the archive without re-running the export
- The retrieval URL is a bearer link (UUID token); no additional authentication is required to poll or download while the ticket is valid — review this policy if authentication is introduced

**`kwic`** - KWIC query and progressive loading settings
- `use_multiprocessing` - Enable year-range shard parallelism; must be `true` in production and `false` in development/debug mode where `BackgroundTasks` is used
- `num_processes` - Number of parallel worker processes for multiprocess shard execution (default: `8`)
- `num_shards` - Number of year-range partitions; must be ≥ `num_processes` for load balancing (default: `24`)
- `cut_off` - Maximum concordance hits fetched from CWB per query (default: `500000`)
- `download_wait_timeout_s` - Seconds the download endpoint block-polls for a ticket to reach `READY` before returning `503`; increase for very large queries on slow hardware (default: `300`)
- `stall_timeout_seconds` - The ticket fails when no shard finishes within this many seconds (default: `600`)
- `max_runtime_seconds` - The ticket fails when its shards run longer than this, even while they keep finishing (default: `3300`). The worker also stops the shards 120 seconds before the ticket reaches `cache.max_absolute_lifetime_seconds` (counted from submission, including queue time), so that it can still write the error

**`ngrams`** - N-gram ticket settings
- `num_processes` - Shard child processes per N-gram ticket (default: `8`)
- `num_shards` - Year-range partitions per N-gram ticket (default: `32`)
- `partial_write_interval_seconds` - Minimum seconds between partial-result writes while a ticket runs; the final result is always written (default: `5`)
- `stall_timeout_seconds` - The ticket fails when no shard finishes within this many seconds (default: `600`)
- `max_runtime_seconds` - The ticket fails when its shards run longer than this, even while they keep finishing (default: `3300`). The worker also stops the shards 120 seconds before the ticket reaches `cache.max_absolute_lifetime_seconds` (counted from submission, including queue time), so that it can still write the error

When a stall timeout or ceiling is reached, or a shard child dies, the worker stops all shard children of that ticket, marks the ticket as failed ("Failed to generate KWIC results" or "Failed to generate n-gram results") and takes the next ticket.

**`celery`** - Background task queue configuration (required for production ticket execution)
- `broker_url` - Redis connection URL for task queue
- `result_backend` - Redis connection URL for result storage
- `worker_concurrency` - Number of concurrent Celery worker processes
- `result_expires` - Task result expiration time in seconds
- `default_queue` - Queue name consumed by the general-purpose Celery worker (default: `celery`)
- `multiprocessing_queue` - Queue name consumed by the KWIC worker (default: `multiprocessing`)
- `ngrams_queue` - Queue name consumed by the N-gram worker (default: `ngrams`)

**`fastapi`** - Web API configuration
- `origins` - CORS allowed origins list

**Operational notes:**
- The `cache.root_dir` volume must be shared between API and Celery worker containers so ticket artifacts are accessible across processes
- Cache settings apply globally to all ticket-based endpoints (KWIC, speeches, and word-trend speeches)
- KWIC ticket artifacts use a per-ticket directory layout: `{cache.root_dir}/{ticket_id}/shard_NNNN.feather` files accumulate atomically during `PARTIAL` status and are merged into `{ticket_id}/merged.feather` at `READY`; the shard files are deleted after merge; the whole directory is removed at TTL expiry. Speeches and word-trend speeches tickets use a single flat feather file per ticket.
- Archive artifacts are stored as `.jsonl.gz` or `.zip` files under `cache.root_dir/archives/`; this subdirectory is created automatically at startup
- Both feather and archive artifacts share the same `max_artifact_bytes` capacity pool; size `max_artifact_bytes` to accommodate both (feather files are typically small; a 50k-speech `.jsonl.gz` is approximately 50–200 MB compressed)
- Partial archive files (`.partial` suffix) written by a failed task are cleaned up automatically on the next startup or background cleanup cycle
- Cleanup runs automatically at `cleanup_interval_seconds` frequency to remove expired tickets
- When `ticket_state_backend_url` is set, pending-job counts, artifact-byte limits, and ticket metadata are enforced through that shared backend rather than per-process memory
- If multiple environments point at the same Redis deployment, `ticket_state_prefix` must differ so ticket state does not collide across environments

### Runtime environment variables

The runtime deployment layer is expected to provide environment variables such as:

- `SWEDEB_CONFIG_PATH`
- `SWEDEB_DATA_FOLDER`
- `SWEDEB_IMAGE_TAG`
- `SWEDEB_PORT`
- `SWEDEB_HOST_PORT`
- `SWEDEB_METADATA_FILENAME`

See the archived [ENVIRONMENT_VARIABLE.md](./archive/ENVIRONMENT_VARIABLE.md) for the older variable inventory reference.

### Secrets and credentials

Secrets are split by phase:

- CI credentials: GitHub Actions uses `GITHUB_TOKEN` for repository and package operations, and may use `CWB_REGISTRY_TOKEN` for cross-organization package access during image builds.
- Runtime secrets: host-specific `.env` files, environment files, and mounted config/secrets should be managed outside the repository.

Do not treat checked-in config files as the place for production secrets. Checked-in config should be treated as repository defaults or examples, not the authoritative production secret store.

### Build-time versus runtime configuration

Keep these concerns separate:

- Build-time: `FRONTEND_VERSION` is a Docker build argument that determines which frontend release is bundled into the image.
- Runtime: `SWEDEB_*` variables and the mounted `config.yml` determine how the application starts and where it finds its data.

At the time of writing, the checked-in GitHub build workflows use the shared build script, and that script does not explicitly pass `FRONTEND_VERSION` into `docker build`. Any assumed frontend-version policy should therefore be verified against the current Dockerfile and build scripts rather than inferred from branch names alone.

## Data Layout

Operationally, the application depends on mounted corpus assets, registry data, and metadata files that match the configured paths inside the container.

The current checked-in config expects a versioned data layout with these functional groups:

- CWB registry data
- metadata database
- DTM artifacts
- tagged-frame input data
- speech/bootstrap corpus data

A minimal conceptual layout looks like this:

```text
/data/
  registry/
  swedeb/
    metadata/
      riksprot_metadata.vX.Y.Z.db
    vX.Y.Z/
      dtm/
      tagged_frames/
      speeches/
        bootstrap_corpus/
```

The exact host layout is less important than the invariant that mounted paths and `config.yml` agree. If the host uses a different directory structure, update the mounted config rather than assuming the checked-in sample paths are valid everywhere.

Versioning matters operationally:

- metadata version is tracked under `metadata.version`
- corpus assets are stored under versioned directories
- deployment should not silently mix incompatible corpus and metadata versions

Redis is treated as ephemeral runtime state. Task queue entries and task execution state are stored in Redis by the Celery integration, but these are short-lived and do not require persistent backup. Redis persistence (`appendonly yes`) is enabled in `docker/redis.container` as a convenience for crash recovery of in-flight tasks, not as a primary data store.

The same Redis deployment now also carries shared ticket-control-plane state when `cache.ticket_state_backend_url` is configured. That state remains ephemeral, but it is operationally important because it holds pending-ticket counts, artifact-byte accounting, and ticket metadata that allow multi-process API instances to observe the same ticket lifecycle.

## Build Artifacts

The current build/release process produces these operational artifacts:

| Artifact                | Produced by                                | Location                           | Operational use                    |
|-------------------------|--------------------------------------------|------------------------------------|------------------------------------|
| Backend container image | `.github/scripts/build-and-push-image.sh`  | `ghcr.io/humlab-swedeb/swedeb-api` | Deployed runtime artifact          |
| Python wheel            | `prepare-release-assets.sh` and `uv build` | `dist/` and GitHub release assets  | Release artifact, packaging output |
| GitHub release notes    | semantic-release                           | GitHub Releases                    | Production release record          |
| Git tags                | semantic-release                           | Git repository                     | Production version tracking        |
| Bundled frontend assets | `docker/Dockerfile` during image build     | `/app/public` inside the image     | Frontend served by the API image   |

Environment tag policy is:

- Test: `{version}-test`, `test`, `test-latest`
- Staging: `{version}-staging`, `staging`
- Production: `{version}`, `{major}`, `{minor}`, `latest`, `production`

The build script also builds a wheel into `docker/wheels/` as an intermediate step before the Docker build. That intermediate directory is part of the build process, not a runtime artifact to preserve.

## Deployment Flow

The operational deployment path is:

1. A workflow builds and publishes the target image tag to GHCR.
2. The operator selects the correct tag for the target environment.
3. The target host pulls the new image.
4. The runtime service is reinstalled or restarted with the intended config and image tag.
5. Post-deployment verification is performed before the rollout is considered complete.

Environment-specific expectations:

- Test and staging commonly use the floating environment tags (`test`, `staging`) or their versioned equivalents.
- Production should use a pinned version tag rather than `latest`.

The current FAQ shows the supported Quadlet-oriented update pattern:

```bash
podman image pull ghcr.io/humlab-swedeb/swedeb-api:<tag>
manage-quadlet remove
manage-quadlet install
```

Use the environment-appropriate `<tag>`:

- `staging` or `{version}-staging` for staging
- `test` or `{version}-test` for test
- a specific release version such as `0.7.0` for production

The repository includes helper scripts for remote Quadlet environments:

- `./manage-target <environment> deploy` pulls the image and recreates the Quadlet deployment.
- `./push-files <environment> <local file> <remote relative path>` stages selected local files on the remote host, installs them below `/srv/<deploy-service-user>`, and assigns deploy-service-user ownership.

Example staging configuration update:

```bash
./push-files staging ./config/config.yml configuration/secrets/config.yml
./manage-target staging manage-quadlet install
```

`push-files` accepts only relative destination file paths. For staging, `configuration/secrets/config.yml` resolves to `/srv/swedeb_staging/configuration/secrets/config.yml`; absolute paths and `..` components are rejected.

## CI Pipeline Stages

### Test and staging workflows

The workflows [test.yml](../.github/workflows/test.yml) and [staging.yml](../.github/workflows/staging.yml) follow the same high-level stages:

1. Check out the repository.
2. Set up Python 3.13.
3. Install `uv`.
4. Resolve the version from workflow input or `uv version`.
5. Authenticate to GHCR.
6. Run `.github/scripts/build-and-push-image.sh` for the target environment.

### Production workflow

The workflow [release.yml](../.github/workflows/release.yml) adds release-management stages before the image build:

1. Check out the full repository history.
2. Set up Node.js and Python 3.13.
3. Install `uv`.
4. Install `semantic-release` dependencies with `npm ci`.
5. Run `semantic-release`.
6. Build and push the production image only if a new release was actually published.

## CD Trigger and Release Process

Current triggers are:

- `test.yml`: push to `test`, or manual `workflow_dispatch` with an optional `version`
- `staging.yml`: push to `staging`, or manual `workflow_dispatch` with an optional `version`
- `release.yml`: push to `main`, or manual `workflow_dispatch`

The production release process is governed by `.releaserc.yml` and `prepare-release-assets.sh`:

- semantic-release analyzes Conventional Commits on `main`
- it determines the next release version
- it updates versioned release artifacts, including `pyproject.toml`
- `prepare-release-assets.sh` syncs `api_swedeb/__init__.py` and builds the wheel
- semantic-release publishes the GitHub release and changelog
- the workflow then builds and pushes the production image with production tags

Operationally, this means:

- test and staging build images directly from the branch state
- production first creates a formal release, then publishes the deployable image for that release

### Hotfix and emergency release notes

- Prefer the normal promotion path through `dev` → `test` → `staging` → `main` when time allows, so the fix is validated in each environment.
- If an operationally urgent production issue requires an emergency release, a direct release path to `main` may be used, but the fix should then be reconciled back into the active promotion branches.
- Use the same release mechanics as normal production releases: a valid Conventional Commit history, semantic-release on `main`, and a pinned production image tag for rollout.
- Manual `workflow_dispatch` remains available for `test`, `staging`, and `release.yml` when an operator needs to rebuild or publish from the workflow UI rather than waiting for the next branch push.

## Celery Worker Deployment

In production (`development.celery_enabled: true`), background tasks are split across three Celery workers deployed as sibling containers to the API. KWIC and N-gram tickets each have their own worker, so a long N-gram ticket does not delay KWIC tickets.

Quadlet files:

- `docker/quadlets/redis.container`: Redis 7 service; uses `appendonly yes` for AOF persistence
- `docker/quadlets/celery-worker.container`: default-queue Celery worker for word-trend speeches and other lightweight jobs
- `docker/quadlets/multiprocessing-worker.container`: solo-pool Celery worker for KWIC tickets on the `multiprocessing` queue (container `swedeb-multiprocessing-worker`)
- `docker/quadlets/ngrams-worker.container`: solo-pool Celery worker for N-gram tickets on the `ngrams` queue (container `swedeb-ngrams-worker`)
- `docker/quadlets/swedeb-app.container`: API container
- `docker/quadlets/swedeb-app.network`: private Podman network shared by the API, the workers and Redis

The default worker starts with:

```
celery -A api_swedeb.celery_tasks worker --loglevel=info --concurrency=4 --queues=celery
```

The KWIC and N-gram workers start with:

```
celery -A api_swedeb.celery_tasks worker --loglevel=info --pool=solo --concurrency=1 --queues=multiprocessing
celery -A api_swedeb.celery_tasks worker --loglevel=info --pool=solo --concurrency=1 --queues=ngrams
```

Each runs one ticket at a time and starts that ticket's shard children itself (`kwic.num_processes` and `ngrams.num_processes`). The children are forked from a fork server that the worker starts on its first ticket and keeps running, so after its first ticket a pool worker shows `catatonit` (PID 1, from `RunInit=true`), the Celery process, the fork server and a `multiprocessing` resource tracker, and while it runs a ticket, the shard children under the fork server. At start-up, the KWIC worker loads only the speech index and the N-gram worker loads nothing; the default worker loads the full corpus.

Workers do not prefetch (`worker_prefetch_multiplier=1`, `worker_disable_prefetch=True` in `api_swedeb/celery_app.py`). A ticket waiting behind a running one stays in Redis, where `redis-cli LLEN <queue>` counts it, and no busy worker holds it. Tasks are acknowledged when they start (`task_acks_late` is not set), so a ticket that is running when its worker restarts is not run again; it stays `pending` or `partial` until it expires.

The worker reads its configuration from `SWEDEB_CONFIG_PATH` during the `worker_init` signal, then calls `configure_celery()` to apply broker and backend URLs. In the Quadlets, `SWEDEB_CONFIG_PATH` is set explicitly to `/app/config/config.yml`, which matches the mounted runtime config path.

The shared image entrypoint executes any explicit container command before falling back to the default Uvicorn startup. This allows the worker Quadlet to run `celery ... worker` while the API container continues to boot the web app by default.

The deployed Celery broker/backend URL must target the Redis container on the shared Podman network, not `localhost`. The checked-in production config uses `redis://redis:6379/0`, and the Redis Quadlet publishes a stable in-network alias `redis` for that purpose.

The API routes KWIC tickets to `celery.multiprocessing_queue`, N-gram tickets to `celery.ngrams_queue`, and ticketed speeches and word-trend speeches to `celery.default_queue`. The queue names in `config.yml` must stay aligned with the `--queues=` arguments in the worker Quadlets. Install `ngrams-worker.container` before deploying an API that routes to `ngrams`; without that worker, N-gram tickets wait in the queue until they expire.

Service dependency order: `redis.service` must be running before `celery-worker.service`, `multiprocessing-worker.service`, `ngrams-worker.service`, and the API service. The API and worker units declare that relationship explicitly, and `BindsTo=` plus `PartOf=` ensure they are restarted when Redis is restarted so their Celery clients reconnect cleanly.

The `Network=swedeb-app.network` setting already makes Quadlet generate the required network dependency. Do not add manual `Requires=` or `After=` lines that reference `swedeb-app.network` directly; that is a Quadlet file name, not a valid systemd unit name.

The API container, the three Celery worker containers, and the Redis container must all be on the same Podman network (`swedeb-app.network`). The API and workers must share a common writable volume mounted at `cache.root_dir` (default: `/tmp/swedeb-kwic-cache`) so that ticket artifacts written by workers are visible to the API when a client polls for results. They must also agree on the same `cache.ticket_state_backend_url` and `cache.ticket_state_prefix` so ticket counters and metadata are shared across processes.

Restarting a KWIC or N-gram worker ends the ticket it is running. Check that both are idle first: their queues are empty and `podman top <container> pid ppid args` shows no process under the fork server. To restart the workers after a deployment:

```bash
systemctl --user restart multiprocessing-worker.service ngrams-worker.service celery-worker.service
systemctl --user status multiprocessing-worker.service ngrams-worker.service celery-worker.service
journalctl --user -u multiprocessing-worker.service -n 100
journalctl --user -u ngrams-worker.service -n 100
journalctl --user -u celery-worker.service -n 100
```

On a host that deploys with `docker/standalone/Makefile`, `make status` shows the containers, queue lengths, pool-worker processes and recent tasks, and `make check-idle` fails while a ticket is queued or running (status `pending` or `partial` in Redis, which covers the time before the shard pool starts and after it ends, when the result is merged and written), while a pool worker has shard children or queued tickets, and when it cannot read Redis. `make deploy EXPECT_COMMIT=<sha>` stops unless the backend commit that `build-image` resolves and builds starts with `<sha>`.

Each shard run is logged by the worker that runs it, for example `n-gram shards starting: 32 shards, 8 processes, years 1867-2022` and `n-gram shards finished in 338.2 s: 32 shards`, or `n-gram shards failed after ...` with the number of shards that finished.

### Stuck worker

When tickets stop completing, capture the state before restarting anything; a restart destroys the evidence.

1. Copy `scripts/capture_stuck_worker.sh` to the host (`make fetch` in the standalone build folder downloads it) and run it as the service user:

   ```bash
   WORKER_CONTAINER=swedeb-ngrams-worker QUEUES="ngrams multiprocessing celery" ./capture_stuck_worker.sh
   SINCE=-12h ./capture_stuck_worker.sh        # wider log window; default -6h
   ```

   The script only reads state and writes it to `~/stuck-worker-<timestamp>/`. It looks for the KWIC worker (`*multiprocessing-worker*`) unless `WORKER_CONTAINER` names another container, and measures the `multiprocessing` and `celery` queues unless `QUEUES` is set. It asks for `sudo` once, for the kernel log and `py-spy`, and skips those steps without it.
2. `py-spy` shows where each worker process is blocked. The script uses `py-spy` from `PATH`; otherwise it extracts the binary from a `py_spy-*.whl` wheel named by `PY_SPY_WHEEL`, or the newest one in the script folder, the current folder, `~` or `~/Downloads`. Nothing is installed in the image.
3. For analysis, send `01-kernel-oom.txt`, `05-worker-processes.txt`, the `07-py-spy-*` files and `11-redis-llen-*.txt`; add the worker log `08-worker-log.txt` when the question is what the worker last did.
4. Then restart the worker, for example `systemctl --user restart ngrams-worker.service`.

The worker journal is the record of when each ticket was received and finished. Keep it at least as long as the time between an incident and its analysis: check `journalctl --user --disk-usage` and the `SystemMaxUse=` and `MaxRetentionSec=` settings in `/etc/systemd/journald.conf`. After a deployment, confirm that task lines reach the journal:

```bash
journalctl --user -u ngrams-worker.service --since -1h --no-pager -o cat | grep -E 'Task .*(received|succeeded|failed)'
```

## Post-Deployment Verification

Use verification steps that confirm the running container, the API surface, and the bundled frontend assets.

Recommended checks:

- confirm the service/container is running
- confirm the expected image tag was deployed
- check the API docs endpoint
- verify that the bundled frontend marker file exists and matches expectations
- review startup logs for configuration or asset errors

Short operator checklist:

- Confirm the expected image tag was pulled and the service restarted cleanly.
- Confirm `http://localhost:<port>/docs` responds from the target environment.
- Confirm `/app/public/.frontend_version` exists in the running container and matches expectations.
- Confirm `/app/public/index.html` exists in the running container.
- Confirm Redis is running and accepting connections.
- Confirm the default Celery worker started and shows as `READY` in its logs.
- Confirm the KWIC (`multiprocessing-worker.service`) and N-gram (`ngrams-worker.service`) workers started and show as `READY` in their logs.
- Submit at least one ticketed speeches request and one ticketed word-trend speeches request, then confirm status or page retrieval succeeds from the running environment.
- If pending responses are observed during smoke tests, confirm they return a sensible `Retry-After` value that matches `cache.ticket_poll_retry_after_seconds`.
- After a bulk archive prepare request, confirm the response includes `retrieval_url` and `expires_at`, and that the retrieval URL (`GET /v1/downloads/{archive_ticket_id}`) is reachable and returns a valid status response.
- Review recent service logs for startup, configuration, or asset errors before declaring the rollout complete.

For a fuller operator workflow, use [SMOKE_TEST_CHECKLIST.md](./checklists/SMOKE_TEST_CHECKLIST.md).

Useful commands in current operational material:

```bash
curl http://localhost:<port>/docs
journalctl --user -u <service-name> -n 200
journalctl --user -u redis.service -n 50
journalctl --user -u celery-worker.service -n 100
podman exec <container> cat /app/public/.frontend_version
podman exec <container> test -f /app/public/index.html && echo ok
# Confirm Redis accepts connections:
podman exec <redis-container> redis-cli ping
```

The current runtime image does not define a checked-in Docker `HEALTHCHECK`, and this repository does not document a supported `/health` or `/version` endpoint as an operational contract. Use `/docs` plus representative endpoint checks and service logs as the baseline smoke test unless a deployment-specific runbook defines more.

## Rollback Procedure

`TBD`

The repository does not currently contain a single authoritative rollback runbook for deployed environments.

## Health Checks, Observability, and Alerting

Current observability is basic and service-oriented:

- `docker/entrypoint.sh` logs startup progress and the bundled frontend version when the marker file is present
- the entrypoint exits with an error if `/app/public/index.html` is missing
- operators can use `journalctl` and `podman logs` as the primary first-line log sources

Current practical health signals are:

- the service starts successfully
- the frontend files exist in `/app/public`
- the API docs endpoint responds

Alerting is not defined in an authoritative repository runbook at this time.

`TBD`: alert routing, thresholds, ownership, and escalation procedures.

## Backup, Recovery, and Incident Basics

`TBD`

The repository does not currently define an authoritative backup/recovery procedure. No in-repo incident runbook currently specifies recovery ordering, restore sources, or data validation steps after restore.

## Related Resources

- [DEVELOPMENT.md](./DEVELOPMENT.md) for contributor workflow and local development guidance
- [archive/ENVIRONMENT_VARIABLE.md](./archive/ENVIRONMENT_VARIABLE.md) as historical variable inventory reference only
- [FAQ.md](./FAQ.md) for current operational command examples
- [docker/README.md](../docker/README.md) for image-build details
- [archive/DEPLOY_PODMAN.md](./archive/DEPLOY_PODMAN.md) and [archive/DEPLOY_DOCKER.md](./archive/DEPLOY_DOCKER.md) as historical references only
- [archive/TROUBLESHOOTING.md](./archive/TROUBLESHOOTING.md) as historical troubleshooting reference only
