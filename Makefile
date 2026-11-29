UV ?= $(shell command -v uv 2>/dev/null || printf .bootstrap/bin/uv)
PY ?= .venv/bin/python
NPM ?= npm
COMPOSE ?= $(shell docker compose version >/dev/null 2>&1 && printf 'docker compose' || printf docker-compose)
ALPHA_COLIMA_SOCK := $(HOME)/.colima/trump-alpha/docker.sock
ALPHA_DOCKER_HOST ?= $(if $(wildcard $(ALPHA_COLIMA_SOCK)),unix://$(ALPHA_COLIMA_SOCK),$(DOCKER_HOST))
PORT ?= 8792
LAUNCHD_ARGS ?=

.PHONY: install frontend models doctor infra up down ps run standalone test smoke dry-run

install: frontend
	$(UV) sync --locked --python 3.13 --extra dev --extra local --extra media

frontend:
	$(NPM) --prefix frontend ci
	$(NPM) --prefix frontend run build

models:
	$(PY) -m common.model_assets

doctor:
	$(PY) -m app.cli doctor

infra:
	$(if $(ALPHA_DOCKER_HOST),DOCKER_HOST=$(ALPHA_DOCKER_HOST)) $(COMPOSE) up -d --wait redpanda redis qdrant
	$(if $(ALPHA_DOCKER_HOST),DOCKER_HOST=$(ALPHA_DOCKER_HOST)) $(COMPOSE) run --rm topics

up: infra
	$(MAKE) run

down:
	$(if $(ALPHA_DOCKER_HOST),DOCKER_HOST=$(ALPHA_DOCKER_HOST)) $(COMPOSE) down

ps:
	$(if $(ALPHA_DOCKER_HOST),DOCKER_HOST=$(ALPHA_DOCKER_HOST)) $(COMPOSE) ps

run:
	$(PY) -m app.cli serve --port $(PORT)

standalone:
	$(PY) -m app.cli serve --standalone --port $(PORT)

test:
	$(PY) -m pytest -q

smoke dry-run:
	$(PY) -m app.cli dry-run

.PHONY: portfolio-start portfolio-status portfolio-pause portfolio-resume portfolio-cancel portfolio-flatten portfolio-replay launchd-install launchd-stage

portfolio-start: up

portfolio-status portfolio-pause portfolio-resume portfolio-cancel portfolio-flatten:
	$(PY) -m app.cli portfolio $(@:portfolio-%=%) --port $(PORT)

portfolio-replay:
	$(PY) -m app.cli portfolio-replay

launchd-install:
	$(PY) deploy/macos.py --port $(PORT) $(LAUNCHD_ARGS)

launchd-stage: frontend
	$(PY) deploy/stage_macos.py --uv $(UV) --port $(PORT) $(LAUNCHD_ARGS)
