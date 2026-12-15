# Builds the standalone image and deploys it on the host. The build logic is in build-image;
# run `./build-image --help`.
#
# Settings come from ../configuration/secrets/.env or, when that is missing, .env in this
# folder (copy .env.example); the build stops when neither exists. Override any of them on
# the command line, for example:
#   make image BACKEND_TAG=v0.7.0 FRONTEND_TAG=v0.11.0
#   make image OPTS=--no-cache
# The image is also tagged latest only when BACKEND_TAG is main or a semantic version.
#
# Deployment (run as the service user, from the folder that holds this Makefile):
#   make status                         containers, queue sizes, worker processes, recent tasks
#   make deploy EXPECT_COMMIT=<sha>     quadlet-diff, backup, deploy-image, check-idle, restart, verify
#   make rollback                       go back to the image saved by backup
# The steps can also be run one at a time:
#   1. make check-idle     fails while a ticket is queued or running, or a pool worker (KWIC or
#                          N-gram) has shard children or queued tickets
#   2. make backup         tags the running image as $(ROLLBACK_TAG) and pre-<timestamp>
#   3. make fetch          downloads build-image, Dockerfile, this Makefile and the capture script
#   4. make deploy-info    shows the commits that will be built (checks EXPECT_COMMIT when set)
#      make deploy-image   builds $(DEPLOY_IMAGE):$(DEPLOY_TAG) (checks EXPECT_COMMIT against the
#                          commit it builds)
#   5. make quadlet-diff   compares the installed quadlets with the ones on $(SOURCE_REF), ignoring
#                          comments and blank lines; a missing quadlet must be installed first
#   6. make restart        restarts the API and the workers (not Redis)
#   7. make verify         checks containers, image, API and the pool workers' init process
#
# Quadlets are versioned on the host in $(QUADLET_SOURCE_DIR) (a local git repository) and
# installed from there:
#   make fetch-quadlet     downloads the quadlets on $(SOURCE_REF) into $(QUADLET_SOURCE_DIR); stops
#                          when its git repository (~/configuration) has uncommitted changes.
#                          Review and commit the result there, keeping host-specific values
#   make quadlet-install   copies them into $(QUADLET_DIR) and runs systemctl --user daemon-reload

SHELL := /bin/bash

# Passes settings given on the make command line to build-image. Unset ones come from .env or
# the script's defaults.
export BACKEND_TAG FRONTEND_TAG BACKEND_REPO FRONTEND_REPO IMAGE_NAME IMAGE_TAG DOCKERFILE OPTS EXPECT_COMMIT

# The image the quadlets run, and the tag that backup and rollback use.
DEPLOY_IMAGE ?= localhost/swedeb-api
DEPLOY_TAG ?= staging
ROLLBACK_TAG ?= previous
# When set, build-image (deploy-info, deploy-image) stops unless the backend resolves to a commit
# that starts with it. The build checks the commit it builds, so a push in between cannot slip through.
EXPECT_COMMIT ?=

# Where fetch and quadlet-diff get the repository files from.
SOURCE_REF ?= staging
RAW_URL = https://raw.githubusercontent.com/humlab-swedeb/swedeb-api/$(SOURCE_REF)

QUADLET_DIR ?= $(HOME)/.config/containers/systemd
# Where the host keeps its versioned copies of the quadlets before they are installed.
QUADLET_SOURCE_DIR ?= $(HOME)/configuration/quadlets
QUADLETS ?= swedeb-app.container swedeb-app.network celery-worker.container multiprocessing-worker.container \
	ngrams-worker.container redis.container
SERVICES ?= swedeb-app.service celery-worker.service multiprocessing-worker.service ngrams-worker.service

API_CONTAINER ?= swedeb-api
CELERY_CONTAINER ?= swedeb-celery-worker
REDIS_CONTAINER ?= swedeb-redis
# The solo workers that run KWIC and N-gram tickets with their own process pools, as
# queue:container:systemd-unit. A restart kills the ticket such a worker runs.
POOL_WORKERS ?= multiprocessing:swedeb-multiprocessing-worker:multiprocessing-worker.service \
	ngrams:swedeb-ngrams-worker:ngrams-worker.service
POOL_CONTAINERS = $(foreach w,$(POOL_WORKERS),$(word 2,$(subst :, ,$(w))))
CONTAINERS = $(API_CONTAINER) $(CELERY_CONTAINER) $(POOL_CONTAINERS) $(REDIS_CONTAINER)
QUEUES ?= ngrams multiprocessing celery
API_URL ?= http://127.0.0.1:8198

# Prints the number of shard children in pool-worker container $$c. An idle worker runs
# catatonit (PID 1) and the Celery worker; after its first ticket the Celery worker also keeps
# a fork server and a resource tracker. Shard children are children of the fork server (or,
# in images before the fork server, of the Celery worker), so every process whose parent is
# not PID 0 or 1 counts, except those two helpers.
SHARD_CHILDREN = podman top $$c pid ppid args | awk 'NR > 1 { \
	pid[NR] = $$1; ppid[NR] = $$2; args[NR] = $$0; if ($$2 == 1) celery = $$1 } \
	END { n = 0; for (r in pid) { if (ppid[r] == 0 || ppid[r] == 1) continue; \
	if (ppid[r] == celery && args[r] ~ /multiprocessing\.(forkserver|resource_tracker)/) continue; n++ } print n }'

# Prints the Redis key of every ticket that is queued or running (status pending or partial). A
# ticket keeps one of these states from submission until its worker has written the result or
# the error, so this also covers the time before a worker starts its shard pool and after the pool
# ends (merging and writing the result), when there are no shard children to count. A ticket whose
# worker was lost stays here until the API's cleanup removes it, after cache.result_ttl_seconds
# without a poll. Fails when Redis cannot be read.
TICKET_STATE_PREFIX ?= swedeb:ticket-state
ACTIVE_TICKETS = podman exec $(REDIS_CONTAINER) sh -c 'set -o pipefail; \
	redis-cli --scan --pattern "$(TICKET_STATE_PREFIX):ticket:*" | while read -r k; do \
	case "$$(redis-cli GET "$$k")" in *"\"status\": \"pending\""*|*"\"status\": \"partial\""*) echo "$$k";; esac; \
	done'

.PHONY: image
image:
	@./build-image

.PHONY: info
info:
	@./build-image --info

.PHONY: status
status:
	@echo "== Containers"
	@podman ps -a --filter 'name=^swedeb-' --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}\t{{.ImageID}}'
	@echo
	@echo "== Queues (waiting tickets)"
	@for q in $(QUEUES); do \
		printf '%-16s %s\n' "$$q" "$$(podman exec $(REDIS_CONTAINER) redis-cli LLEN $$q)"; \
	done
	@printf '%-16s %s\n' "unacked" "$$(podman exec $(REDIS_CONTAINER) redis-cli HLEN unacked)"
	@echo
	@for w in $(POOL_WORKERS); do \
		IFS=: read -r q c u <<< "$$w"; \
		echo "== $$c processes"; \
		podman top $$c pid ppid rss etime state args || continue; \
		n=$$($(SHARD_CHILDREN)); \
		if [ "$$n" -gt 0 ]; then echo "-> busy ($$n shard children)"; else echo "-> idle"; fi; \
		echo; \
	done
	@echo "== Memory and CPU"
	@podman stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}' $(CONTAINERS)
	@echo
	@for w in $(POOL_WORKERS); do \
		IFS=: read -r q c u <<< "$$w"; \
		echo; \
		echo "== Recent tasks on $$c (last hour)"; \
		journalctl --user -u $$u --since -1h --no-pager -o cat \
			| grep -E 'Task .*(received|succeeded|failed|raised)' | tail -n 10 | grep . || echo "(none)"; \
	done

.PHONY: check-idle
check-idle:
	@busy=0; \
	active=$$($(ACTIVE_TICKETS)) || { echo "check-idle: cannot read ticket state from $(REDIS_CONTAINER)" >&2; exit 1; }; \
	echo "tickets queued or running: $$(grep -c . <<< "$$active")"; \
	if [ -n "$$active" ]; then echo "$$active"; busy=1; fi; \
	for w in $(POOL_WORKERS); do \
		IFS=: read -r q c u <<< "$$w"; \
		queued=$$(podman exec $(REDIS_CONTAINER) redis-cli LLEN $$q); \
		if ! podman container exists $$c; then \
			echo "$$q queue: $$queued, $$c: not running"; \
			[ "$$queued" = 0 ] || busy=1; \
			continue; \
		fi; \
		n=$$($(SHARD_CHILDREN)); \
		echo "$$q queue: $$queued, $$c shard children: $$n"; \
		if [ "$$queued" != 0 ] || [ "$$n" -gt 0 ]; then \
			podman top $$c pid ppid etime args; \
			busy=1; \
		fi; \
	done; \
	if [ $$busy != 0 ]; then \
		echo "check-idle: a ticket is queued or running, or a pool worker is busy; a restart would kill it" >&2; \
		exit 1; \
	fi; \
	echo "idle"

.PHONY: backup
backup:
	@stamp=pre-$$(date +%Y%m%d-%H%M%S); \
	podman tag $(DEPLOY_IMAGE):$(DEPLOY_TAG) $(DEPLOY_IMAGE):$(ROLLBACK_TAG) $(DEPLOY_IMAGE):$$stamp && \
	echo "tagged $$(podman image inspect $(DEPLOY_IMAGE):$(DEPLOY_TAG) --format '{{.Id}}' | cut -c1-12) as $(ROLLBACK_TAG) and $$stamp"

.PHONY: fetch
fetch:
	@for f in build-image Dockerfile Makefile; do \
		curl -fsSL -o "$$f.new" "$(RAW_URL)/docker/standalone/$$f" && mv "$$f.new" "$$f" && echo "fetched $$f"; \
	done
	@curl -fsSL -o capture_stuck_worker.sh "$(RAW_URL)/scripts/capture_stuck_worker.sh" && echo "fetched capture_stuck_worker.sh"
	@chmod +x build-image capture_stuck_worker.sh

.PHONY: deploy-info
deploy-info:
	@IMAGE_NAME=$(DEPLOY_IMAGE) IMAGE_TAG=$(DEPLOY_TAG) ./build-image --info

# build-image prints the same lines as deploy-info and checks EXPECT_COMMIT before it builds.
.PHONY: deploy-image
deploy-image:
	@IMAGE_NAME=$(DEPLOY_IMAGE) IMAGE_TAG=$(DEPLOY_TAG) ./build-image

.PHONY: quadlet-diff
quadlet-diff:
	@status=0; \
	for f in $(QUADLETS); do \
		if [ ! -f "$(QUADLET_DIR)/$$f" ]; then \
			echo "missing: $$f (install it with make fetch-quadlet, then make quadlet-install)"; \
			status=1; \
			continue; \
		fi; \
		if diff -u -B -I '^[[:space:]]*#' --label "$(SOURCE_REF)/$$f" --label "$(QUADLET_DIR)/$$f" \
			<(curl -fsSL "$(RAW_URL)/docker/quadlets/$$f") "$(QUADLET_DIR)/$$f"; then \
			echo "same: $$f"; \
		else \
			status=1; \
		fi; \
	done; \
	if [ $$status != 0 ]; then \
		echo "quadlet-diff: the quadlets differ; update $(QUADLET_SOURCE_DIR) (make fetch-quadlet), keep host-specific values, then make quadlet-install" >&2; \
	fi; \
	exit $$status

.PHONY: fetch-quadlet
fetch-quadlet:
	@mkdir -p "$(QUADLET_SOURCE_DIR)"
	@if git -C "$(QUADLET_SOURCE_DIR)" rev-parse --git-dir >/dev/null 2>&1; then \
		changes=$$(git -C "$(QUADLET_SOURCE_DIR)" status --porcelain); \
		if [ -n "$$changes" ]; then \
			echo "$$changes"; \
			echo "fetch-quadlet: the repository $$(git -C "$(QUADLET_SOURCE_DIR)" rev-parse --show-toplevel) has uncommitted changes; commit or stash them first" >&2; \
			exit 1; \
		fi; \
	fi
	@for f in $(QUADLETS); do \
		curl -fsSL -o "$(QUADLET_SOURCE_DIR)/$$f.new" "$(RAW_URL)/docker/quadlets/$$f" || exit 1; \
		if cmp -s "$(QUADLET_SOURCE_DIR)/$$f.new" "$(QUADLET_SOURCE_DIR)/$$f"; then \
			unlink "$(QUADLET_SOURCE_DIR)/$$f.new"; echo "unchanged: $$f"; \
		else \
			mv "$(QUADLET_SOURCE_DIR)/$$f.new" "$(QUADLET_SOURCE_DIR)/$$f"; echo "fetched: $$f"; \
		fi; \
	done
	@if git -C "$(QUADLET_SOURCE_DIR)" rev-parse --git-dir >/dev/null 2>&1; then \
		git -C "$(QUADLET_SOURCE_DIR)" status --short -- .; \
		echo "review with git -C $(QUADLET_SOURCE_DIR) diff, restore host-specific values, commit, then make quadlet-install"; \
	else \
		echo "fetch-quadlet: $(QUADLET_SOURCE_DIR) is not in a git repository; review the files before make quadlet-install" >&2; \
	fi

.PHONY: quadlet-install
quadlet-install:
	@for f in $(QUADLETS); do \
		[ -f "$(QUADLET_SOURCE_DIR)/$$f" ] || { echo "quadlet-install: $(QUADLET_SOURCE_DIR)/$$f not found; run make fetch-quadlet" >&2; exit 1; }; \
	done
	@mkdir -p "$(QUADLET_DIR)"
	@for f in $(QUADLETS); do \
		if cmp -s "$(QUADLET_SOURCE_DIR)/$$f" "$(QUADLET_DIR)/$$f"; then \
			echo "unchanged: $$f"; \
		else \
			install -m 0644 "$(QUADLET_SOURCE_DIR)/$$f" "$(QUADLET_DIR)/$$f" && echo "installed: $$f"; \
		fi; \
	done
	systemctl --user daemon-reload
	@echo "units reloaded; nothing restarted (make restart restarts the API and the workers)"

.PHONY: restart
restart:
	systemctl --user restart $(SERVICES)

.PHONY: verify
verify:
	@podman ps --filter 'name=^swedeb-' --format '{{.Names}}\t{{.Status}}\t{{.ImageID}}'
	@echo "$(DEPLOY_IMAGE):$(DEPLOY_TAG) = $$(podman image inspect $(DEPLOY_IMAGE):$(DEPLOY_TAG) --format '{{.Id}}')"
	@want=$$(podman image inspect $(DEPLOY_IMAGE):$(DEPLOY_TAG) --format '{{.Id}}'); \
	for c in $(API_CONTAINER) $(CELERY_CONTAINER) $(POOL_CONTAINERS); do \
		got=$$(podman inspect $$c --format '{{.Image}}'); \
		[ "$$got" = "$$want" ] || { echo "verify: $$c does not run $(DEPLOY_IMAGE):$(DEPLOY_TAG)" >&2; exit 1; }; \
	done
	@for i in $$(seq 30); do \
		year=$$(curl -fsS $(API_URL)/v1/metadata/start_year 2>/dev/null) && { echo "API start_year: $$year"; exit 0; }; \
		sleep 2; \
	done; \
	echo "verify: $(API_URL) did not answer within 60 s" >&2; exit 1
	@for w in $(POOL_WORKERS); do \
		IFS=: read -r q c u <<< "$$w"; \
		podman top $$c pid args | sed -n 2p | grep -qE '^ *1 .*(podman-init|catatonit)' \
			&& echo "$$c: init (catatonit) is PID 1" \
			|| { echo "verify: $$c has no init process (RunInit=true missing?)" >&2; exit 1; }; \
	done
	@for w in $(POOL_WORKERS); do \
		IFS=: read -r q c u <<< "$$w"; \
		journalctl --user -u $$u -n 30 --no-pager -o cat | grep -m1 ' ready\.' \
			|| echo "verify: $$c has not logged 'ready' yet; check again with make status" >&2; \
	done

.PHONY: deploy
deploy:
	@$(MAKE) --no-print-directory quadlet-diff
	@$(MAKE) --no-print-directory backup
	@$(MAKE) --no-print-directory deploy-image
	@$(MAKE) --no-print-directory check-idle
	@$(MAKE) --no-print-directory restart
	@$(MAKE) --no-print-directory verify

.PHONY: rollback
rollback:
	podman tag $(DEPLOY_IMAGE):$(ROLLBACK_TAG) $(DEPLOY_IMAGE):$(DEPLOY_TAG)
	systemctl --user restart $(SERVICES)
	@$(MAKE) --no-print-directory verify
