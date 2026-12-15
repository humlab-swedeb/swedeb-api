# Release and Deployment Runbook

Use this runbook to release a new version of `swedeb-api` and `swedeb_frontend` and deploy it to the standalone host. It is a step-by-step companion to [OPERATIONS.md](./OPERATIONS.md), which describes environments, configuration, verification and rollback in more detail.

While the GHCR image workflows are disabled, a GitHub release does not deploy anything. The host builds a local Podman image from Git refs, and the frontend SPA is bundled into that image. A frontend change reaches the server only through a new API image.

## Prerequisites

- Shell access to the host as the service user, in the folder that holds the [standalone Makefile](../docker/standalone/Makefile) and `build-image`.
- Build settings in `../configuration/secrets/.env`, or in `.env` next to `build-image` (see [`.env.example`](../docker/standalone/.env.example)).
- Before a production release, confirm that `Release Backend` is enabled in GitHub Actions. If it is manually disabled, re-enable it there before merging to `main`; merging `.github/workflows/release.yml` does not change that setting.
- No ticket queued or running, or an agreed maintenance window. `make restart` kills running KWIC and N-gram tickets.

## 1. Release the frontend

1. Merge the feature PRs into `dev`.
2. Open a PR from `dev` into `staging` and merge it. The frontend release workflow does not run on `staging`, and no tarball is published. A staging deploy builds from the `staging` branch with `FRONTEND_TAG=staging`.
3. For a versioned release, open a PR from `staging` into `main` and merge it. The workflow runs semantic-release on `main`. It commits the updated `CHANGELOG.md`, tags the commit `v<VERSION>` and creates the GitHub release with notes. It attaches no tarball. If no commit warrants a release, it creates no tag.
4. Check that the workflow run succeeded and that the `v<VERSION>` tag exists on the [releases page](https://github.com/humlab-swedeb/swedeb_frontend/releases). If the run fails when pushing, check that `main` allows the workflow to push the release commit and tag.
5. Merge `main` back into `dev` so the changelog does not drift.

The standalone build does not download release assets. It builds the SPA from the frontend Git ref in `FRONTEND_TAG`: the `staging` branch or a `v<VERSION>` tag. Cutting a frontend release makes that tag available; it does not change the host.

## 2. Release the backend

1. Merge the feature PRs into `dev`.
2. Open a PR from `dev` into `staging` and merge it.
3. For a production release, open a PR from `staging` into `main` and merge it. The `Release Backend` workflow runs semantic-release on `main`. It commits the version bump, tags the commit `v<version>` and creates the GitHub release.
4. Check that the workflow run succeeded and that the `v<version>` tag exists. If the run fails when pushing, check that `main` allows the workflow to push the release commit and tag.
5. Merge `main` back into `dev` so the version and changelog do not drift.
6. Record the commit to deploy: the head of `staging` for a staging deploy, or the commit of the `v<version>` tag for a pinned deploy. This is `BACKEND_SHA`.

The release builds no image and attaches no wheel. The `staging.yml` workflow stays disabled.

## 3. Select the refs to build

1. Set `BACKEND_TAG` and `FRONTEND_TAG` in the `.env` file. Both default to `staging`. Use a branch name or a version tag, such as `v0.7.0`. They are independent, so set both. For a pinned deploy set `BACKEND_TAG=v<backend version>` and `FRONTEND_TAG=v<frontend version>`; the image stays at `DEPLOY_TAG`. A tag's commit is not necessarily the head of any branch, so take `BACKEND_SHA` from `make deploy-info`.
2. Preview the build:

   ```bash
   make deploy-info
   ```

3. Record the backend and frontend commits it prints. `EXPECT_COMMIT` checks only the backend, so confirm the frontend commit yourself.

## 4. Update the Quadlet units (only if they changed)

Before installing units, make sure `~/data/current` points at the corpus folder to serve: `ln -sfn <corpus version> ~/data/current`. The units mount it as `/data`, and a missing path stops the containers from starting. A new corpus version needs only this link, the matching `config.yml` versions and a restart, not a unit change.

1. `make fetch-quadlet` downloads the units from `SOURCE_REF` (default `staging`) into `~/configuration/quadlets`. It stops if that repository has uncommitted changes.
2. Review the diff. Keep host-specific values.
3. Commit the result in `~/configuration`.
4. `make quadlet-install` copies the units into `~/.config/containers/systemd` and reloads the user manager. It restarts nothing.

Keep `DEPLOY_IMAGE` and `DEPLOY_TAG` aligned with `Image=` in the API and worker units.

## 5. Build and roll out

1. Download the current build and deploy tooling:

   ```bash
   make fetch
   ```

2. Deploy:

   ```bash
   make deploy EXPECT_COMMIT="${BACKEND_SHA:?set BACKEND_SHA}"
   ```

   `make deploy` runs these targets in order:

   | Target | Action |
   |---|---|
   | `quadlet-diff` | Compares installed units with `SOURCE_REF`. A missing unit or a substantive difference stops the deploy. |
   | `backup` | Tags the current image as `previous` and `pre-<timestamp>`. |
   | `deploy-image` | Builds the candidate. Stops if the backend commit does not start with `EXPECT_COMMIT`. |
   | `check-idle` | Fails while a ticket is queued or running, or a pool worker has shard children. |
   | `restart` | Restarts the API and workers. Redis is not restarted. |
   | `verify` | Checks containers, image IDs, the API and the pool workers' init process. |

3. If the quadlet differences are intentional, run the remaining targets one by one in this order: `backup`, `deploy-image`, `check-idle`, `restart`, `verify`.

### If `check-idle` stops the rollout

The image is already built. Do not rerun `make deploy`: its `backup` step would overwrite `previous` with the candidate. Wait until the workers are idle, then run:

```bash
make check-idle && make restart && make verify
```

### First install

There is no image to back up. Install the units, run `systemctl --user start redis.service`, and follow the same sequence without `backup`.

## 6. Verify

1. `make verify` must pass. Set `API_URL` if the host does not bind `http://127.0.0.1:8198`.
2. Check the frontend marker in the running container:

   ```bash
   podman exec swedeb-api cat /app/public/.frontend_version
   ```

   It names the selected version or ref, not the exact commit. Compare it with the `FRONTEND_TAG` selected in step 3; keep the commit you recorded there as build provenance.
3. Check Redis with `podman exec swedeb-redis redis-cli ping`. Look for `ready.` in all three worker journals.
4. Open `/docs` and the frontend at `/` on the target URL.
5. Work through the [smoke-test checklist](./checklists/SMOKE_TEST_CHECKLIST.md), including small ticketed KWIC, N-gram and speeches queries and a bulk download.
6. Record the deployed backend commit, frontend commit and image ID.

## 7. Roll back

1. Confirm the `previous` tag is the intended image.
2. Run:

   ```bash
   make check-idle && make rollback
   ```

   `make rollback` retags `previous` as the deployed tag, restarts the API and workers, and runs `make verify`. It has no idle check of its own. It restores no configuration, units or data, so check those for compatibility and repeat the smoke tests.
