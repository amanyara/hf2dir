# hf2dir — convenience targets around Docker + local dev.
# Usage: `make help`

IMAGE_NAME ?= hf2dir
REGISTRY   ?=
VERSION    ?=
VENV       ?= .venv

.DEFAULT_GOAL := help

.PHONY: help
help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

.PHONY: build
build: ## Build the docker image (metadata baked in via build.sh)
	IMAGE_NAME=$(IMAGE_NAME) ./build.sh $(if $(VERSION),-t $(VERSION),) $(if $(REGISTRY),-r $(REGISTRY),)

.PHONY: push
push: ## Build and push to $(REGISTRY) (requires REGISTRY=...)
	IMAGE_NAME=$(IMAGE_NAME) ./build.sh $(if $(VERSION),-t $(VERSION),) -r $(REGISTRY) -p

.PHONY: up
up: ## Start web + worker via docker compose
	docker compose up -d --build

.PHONY: down
down: ## Stop the stack
	docker compose down

.PHONY: logs
logs: ## Tail compose logs
	docker compose logs -f --tail=100

.PHONY: venv
venv: ## Create local dev virtualenv and install deps
	python3 -m venv $(VENV) && $(VENV)/bin/pip install -U pip && \
		$(VENV)/bin/pip install -r requirements.txt httpx

.PHONY: test
test: ## Run the unit test suite
	$(VENV)/bin/pytest -q

.PHONY: clean
clean: ## Remove local caches / build artifacts
	rm -rf .pytest_cache **/__pycache__ .pytest_logs
