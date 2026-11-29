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
#   1. make check-idle     fails while the multiprocessing worker runs or has queued a ticket
#   2. make backup         tags the running image as $(ROLLBACK_TAG) and pre-<timestamp>
#   3. make fetch          downloads build-image, Dockerfile, this Makefile and the capture script
#   4. make deploy-info    shows the commits that will be built (checks EXPECT_COMMIT when set)
#      make deploy-image   builds $(DEPLOY_IMAGE):$(DEPLOY_TAG)
#   5. make quadlet-diff   compares the installed quadlets with the ones on $(SOURCE_REF), ignoring
#                          comments and blank lines
#   6. make restart        restarts the API and both workers (not Redis)
#   7. make verify         checks containers, image, API and the worker's init process

SHELL := /bin/bash

# Passes settings given on the make command line to build-image. Unset ones come from .env or
# the script's defaults.
export BACKEND_TAG FRONTEND_TAG BACKEND_REPO FRONTEND_REPO IMAGE_NAME IMAGE_TAG DOCKERFILE OPTS

# The image the quadlets run, and the tag that backup and rollback use.
DEPLOY_IMAGE ?= localhost/swedeb-api
DEPLOY_TAG ?= staging
ROLLBACK_TAG ?= previous
# When set, deploy-info and deploy-image stop unless the backend resolves to a commit that starts with it.
EXPECT_COMMIT ?=

# Where fetch and quadlet-diff get the repository files from.
SOURCE_REF ?= staging
RAW_URL = https://raw.githubusercontent.com/humlab-swedeb/swedeb-api/$(SOURCE_REF)

QUADLET_DIR ?= $(HOME)/.config/containers/systemd
QUADLETS ?= swedeb-app.container swedeb-app.network celery-worker.container multiprocessing-worker.container redis.container
SERVICES ?= swedeb-app.service celery-worker.service multiprocessing-worker.service

API_CONTAINER ?= swedeb-api
CELERY_CONTAINER ?= swedeb-celery-worker
WORKER_CONTAINER ?= swedeb-multiprocessing-worker
REDIS_CONTAINER ?= swedeb-redis
CONTAINERS = $(API_CONTAINER) $(CELERY_CONTAINER) $(WORKER_CONTAINER) $(REDIS_CONTAINER)
QUEUES ?= multiprocessing celery
API_URL ?= http://127.0.0.1:8198

# The idle multiprocessing worker has two processes: catatonit (PID 1) and the Celery worker.
# A KWIC or N-gram ticket adds pool children.
IDLE_WORKER_PROCESSES = 2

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
	@echo "== Multiprocessing worker processes"
	@podman top $(WORKER_CONTAINER) pid ppid rss etime state args
	@n=$$(podman top $(WORKER_CONTAINER) pid | tail -n +2 | grep -c .); \
	if [ "$$n" -gt $(IDLE_WORKER_PROCESSES) ]; then echo "-> busy ($$n processes)"; else echo "-> idle"; fi
	@echo
	@echo "== Memory and CPU"
	@podman stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}' $(CONTAINERS)
	@echo
	@echo "== Recent tasks on the multiprocessing worker (last hour)"
	@journalctl --user -u multiprocessing-worker.service --since -1h --no-pager -o cat \
		| grep -E 'Task .*(received|succeeded|failed|raised)' | tail -n 10 | grep . || echo "(none)"

.PHONY: check-idle
check-idle:
	@queued=$$(podman exec $(REDIS_CONTAINER) redis-cli LLEN multiprocessing); \
	n=$$(podman top $(WORKER_CONTAINER) pid | tail -n +2 | grep -c .); \
	echo "multiprocessing queue: $$queued, worker processes: $$n"; \
	if [ "$$queued" != 0 ] || [ "$$n" -gt $(IDLE_WORKER_PROCESSES) ]; then \
		podman top $(WORKER_CONTAINER) pid ppid etime args; \
		echo "check-idle: the multiprocessing worker is busy; a restart would kill its ticket" >&2; \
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
	@out=$$(IMAGE_NAME=$(DEPLOY_IMAGE) IMAGE_TAG=$(DEPLOY_TAG) ./build-image --info) || exit 1; \
	echo "$$out"; \
	if [ -n "$(EXPECT_COMMIT)" ] && ! grep -q '^Backend: .* -> $(EXPECT_COMMIT)' <<< "$$out"; then \
		echo "deploy-info: the backend commit does not start with $(EXPECT_COMMIT)" >&2; \
		exit 1; \
	fi

.PHONY: deploy-image
deploy-image: deploy-info
	@IMAGE_NAME=$(DEPLOY_IMAGE) IMAGE_TAG=$(DEPLOY_TAG) ./build-image

.PHONY: quadlet-diff
quadlet-diff:
	@status=0; \
	for f in $(QUADLETS); do \
		if diff -u -B -I '^[[:space:]]*#' --label "$(SOURCE_REF)/$$f" --label "$(QUADLET_DIR)/$$f" \
			<(curl -fsSL "$(RAW_URL)/docker/quadlets/$$f") "$(QUADLET_DIR)/$$f"; then \
			echo "same: $$f"; \
		else \
			status=1; \
		fi; \
	done; \
	if [ $$status != 0 ]; then \
		echo "quadlet-diff: the quadlets differ; keep host-specific values, then run systemctl --user daemon-reload" >&2; \
	fi; \
	exit $$status

.PHONY: restart
restart:
	systemctl --user restart $(SERVICES)

.PHONY: verify
verify:
	@podman ps --filter 'name=^swedeb-' --format '{{.Names}}\t{{.Status}}\t{{.ImageID}}'
	@echo "$(DEPLOY_IMAGE):$(DEPLOY_TAG) = $$(podman image inspect $(DEPLOY_IMAGE):$(DEPLOY_TAG) --format '{{.Id}}')"
	@want=$$(podman image inspect $(DEPLOY_IMAGE):$(DEPLOY_TAG) --format '{{.Id}}'); \
	for c in $(API_CONTAINER) $(CELERY_CONTAINER) $(WORKER_CONTAINER); do \
		got=$$(podman inspect $$c --format '{{.Image}}'); \
		[ "$$got" = "$$want" ] || { echo "verify: $$c does not run $(DEPLOY_IMAGE):$(DEPLOY_TAG)" >&2; exit 1; }; \
	done
	@for i in $$(seq 30); do \
		year=$$(curl -fsS $(API_URL)/v1/metadata/start_year 2>/dev/null) && { echo "API start_year: $$year"; exit 0; }; \
		sleep 2; \
	done; \
	echo "verify: $(API_URL) did not answer within 60 s" >&2; exit 1
	@podman top $(WORKER_CONTAINER) pid args | sed -n 2p | grep -qE '^ *1 .*(podman-init|catatonit)' \
		&& echo "multiprocessing worker: init (catatonit) is PID 1" \
		|| { echo "verify: the multiprocessing worker has no init process (RunInit=true missing?)" >&2; exit 1; }
	@journalctl --user -u multiprocessing-worker.service -n 30 --no-pager -o cat | grep -m1 ' ready\.' \
		|| echo "verify: the multiprocessing worker has not logged 'ready' yet; check again with make status" >&2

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
