PYTHON ?= python3
VENV := .venv
BIN := $(VENV)/bin
IMAGE ?= storecloud:local
FAKE_STORE := http://127.0.0.1:8100/api/v1/stores/ica-teststad

.DEFAULT_GOAL := help
.PHONY: help install test lint acceptance dev run image docker deploy watch _deploy

help:
	@echo 'make install      Create .venv and install the project with dev tools'
	@echo 'make test         Unit tests (no network needed)'
	@echo 'make lint         Ruff'
	@echo 'make acceptance   Acceptance tests: the service against the fake store, in one process'
	@echo 'make dev          Fake store (port 8100) and the service; dashboard on http://localhost:8000'
	@echo 'make run          The service against the store in .env (STORE_API_URL, STORE_API_TOKEN)'
	@echo 'make image        Build the Docker image ($(IMAGE)) from this checkout'
	@echo 'make docker       Build the image and run it with .env; dashboard on http://localhost:8000'
	@echo 'make deploy       Admin on the host: pull main, test, build, replace the container storecloud'
	@echo 'make watch       Foreground poller: runs make deploy when origin/main gets a new commit (WATCH_INTERVAL=10)'

$(BIN)/pytest: pyproject.toml
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install --quiet -e ".[dev]"
	@touch $(BIN)/pytest

install: $(BIN)/pytest

test: install
	$(BIN)/pytest

lint: install
	$(BIN)/ruff check .

acceptance: install
	$(BIN)/pytest acceptance -v

# Both stop with Ctrl-C. A separate database keeps local experiments apart from the real store.
dev: install
	@trap 'kill 0' INT TERM EXIT; \
	$(BIN)/python -m storecloud.fakestore & \
	STORE_API_URL=$(FAKE_STORE) STORE_API_TOKEN=dev-token DATABASE_URL=sqlite:///dev.db \
		$(BIN)/uvicorn --factory storecloud.app:create_app --port 8000

run: install
	$(BIN)/uvicorn --factory storecloud.app:create_app --port 8000

image:
	docker build -t $(IMAGE) .

# The volume keeps the temperature history when you rebuild the image.
docker: image
	docker run --rm -p 8000:8000 --env-file .env -v storecloud-data:/data $(IMAGE)

# Admin deploy on the host (store repo only). Pulls main, tests, builds the image tagged with
# the git SHA, replaces the container `storecloud` and rolls back to the previous image when
# /health does not answer. The .env contents are never printed.
# DEPLOY_TIMEOUT: seconds to wait for /health (default 1800). The wait ends as soon as /health
# answers, and at once if the new container exits (scripts/wait-healthy.sh).
# STOP_TIMEOUT: seconds docker gives the old container to stop gracefully before it is killed.
CONTAINER ?= storecloud
VOLUME ?= storecloud-data
PORT ?= 8000
DEPLOY_TIMEOUT ?= 1800
STOP_TIMEOUT ?= 30

# The SHA is read in a fresh make process so that it is the commit after the pull.
deploy:
	git pull --ff-only origin main
	$(MAKE) test lint
	$(MAKE) --no-print-directory _deploy

_deploy:
	$(eval SHA := $(shell git rev-parse --short=12 HEAD))
	docker build --build-arg APP_VERSION=$(SHA) -t $(CONTAINER):$(SHA) -t $(IMAGE) .
	@if docker container inspect $(CONTAINER) >/dev/null 2>&1; then \
		docker tag $$(docker container inspect -f '{{.Config.Image}}' $(CONTAINER)) $(CONTAINER):previous; \
		docker stop -t $(STOP_TIMEOUT) $(CONTAINER) >/dev/null 2>&1 || true; \
		docker rm -f $(CONTAINER) >/dev/null; \
	fi
	docker run -d --restart unless-stopped --name $(CONTAINER) --env-file .env \
		-v $(VOLUME):/data -p $(PORT):8000 $(CONTAINER):$(SHA) >/dev/null
	@if ! CONTAINER=$(CONTAINER) PORT=$(PORT) DEPLOY_TIMEOUT=$(DEPLOY_TIMEOUT) ./scripts/wait-healthy.sh; then \
		echo "deploy: $(SHA) does not answer on /health; logs:" >&2; \
		docker logs --tail 50 $(CONTAINER) >&2 2>&1; \
		docker rm -f $(CONTAINER) >/dev/null 2>&1; \
		if docker image inspect $(CONTAINER):previous >/dev/null 2>&1; then \
			echo "deploy: restarting the previous image" >&2; \
			docker run -d --restart unless-stopped --name $(CONTAINER) --env-file .env \
				-v $(VOLUME):/data -p $(PORT):8000 $(CONTAINER):previous >/dev/null; \
		fi; \
		exit 1; \
	fi
	@echo "deploy: $(SHA) is running on http://localhost:$(PORT)"

# Foreground poller (scripts/watch-deploy.sh): every WATCH_INTERVAL seconds it checks origin's
# default branch and runs WATCH_DEPLOY_CMD (default `make deploy`) when it has a new commit.
# Ctrl-C or closing the terminal stops it. Nothing is daemonised.
WATCH_INTERVAL ?= 10

watch:
	WATCH_INTERVAL=$(WATCH_INTERVAL) ./scripts/watch-deploy.sh
