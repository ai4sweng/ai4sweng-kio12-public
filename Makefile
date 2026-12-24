# Same verbs as KIO1, kio1.dummy-kios and AI4SWENG-KIO3 (server-build / server-run / status / logs / down).
.DEFAULT_GOAL := help
SHELL := /bin/bash
DOCKER ?= docker
ENV_FILE ?= .env
-include $(ENV_FILE)
KIO_NETWORK ?= kio1-network
KIO12_GPU ?= 1
KIO12_UC2_PORT ?=
export KIO_NETWORK

COMPOSE_FILES := -f docker/compose.yml
ifeq ($(KIO12_GPU),1)
COMPOSE_FILES += -f docker/compose.gpu.yml
endif
ifneq ($(strip $(KIO12_UC2_PORT)),)
COMPOSE_FILES += -f docker/compose.uc2-port.yml
endif
COMPOSE = $(DOCKER) compose --env-file $(ENV_FILE) $(COMPOSE_FILES)
TOKENIZER_URL ?= https://huggingface.co/google/gemma-4-12B-it/resolve/43c9d014b231474fa7212dbb48a762566c2b255d
# Set TOKENIZER_SRC to a local copy of that revision to work without a download.
TOKENIZER_SRC ?=

.PHONY: help env-check tokenizer test build build-handover build-test test-container network up server-build server-run status logs health down config
help: ## Show targets
	@grep -E '^[a-zA-Z0-9_-]+:.*##' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*##"}; {printf "  %-15s %s\n", $$1, $$2}'

env-check: ## Validate .env (file present, variant)
	@test -f $(ENV_FILE) || { echo "missing $(ENV_FILE): cp .env.example .env"; exit 1; }
	@case "$(KIO12_MODEL_VARIANT)" in q4km|q8) ;; *) echo "KIO12_MODEL_VARIANT must be q4km or q8"; exit 1;; esac

tokenizer: ## Download Google's Gemma 4 tokenizer + chat template into assets/tokenizer (git-ignored) and check sha256
	mkdir -p assets/tokenizer
	set -e; for f in $$(awk '{print $$2}' docker/tokenizer-SHA256SUMS); do \
	  if [ -n "$(TOKENIZER_SRC)" ]; then cp -L "$(TOKENIZER_SRC)/$$f" assets/tokenizer/; \
	  else curl -fsSL --retry 3 -o "assets/tokenizer/$$f" "$(TOKENIZER_URL)/$$f"; fi; done
	cp docker/tokenizer-SHA256SUMS assets/tokenizer/SHA256SUMS
	cd assets/tokenizer && sha256sum -c SHA256SUMS

test: ## Unit tests on the host (needs python3 with requirements-dev)
	python3 -m pytest -q tests

build: env-check ## Build the runtime image (CPU only)
	$(COMPOSE) build

TEST_TAG ?= kio12-v3:test
build-test: ## Build the test image (runtime + pytest + tests)
	$(DOCKER) build --target test -t $(TEST_TAG) .

HANDOVER_TAG ?= kio12-v3:handover
build-handover: ## Build the handover image (runtime + tokenizer baked in); tag $(HANDOVER_TAG)
	@test -f assets/tokenizer/SHA256SUMS || { echo "run make tokenizer first"; exit 1; }
	$(DOCKER) build --target handover -t $(HANDOVER_TAG) .

test-container: build-test ## Run the mock-backed tests inside the container (no network, no GPU)
	$(DOCKER) run --rm --network none $(TEST_TAG)

network: ## Create the shared external network if missing
	$(DOCKER) network inspect "$(KIO_NETWORK)" >/dev/null 2>&1 || $(DOCKER) network create "$(KIO_NETWORK)"

config: env-check ## Show the resolved compose config (tokens redacted)
	$(COMPOSE) config | sed -E 's/(TOKEN: ).+/\1<redacted>/'

up: env-check network ## Start detached and wait until healthy
	$(COMPOSE) up -d --wait

server-build: build ## Alias (KIO3 Makefile:29)
server-run: up ## Alias (KIO3 Makefile:31)

status: ## Container status
	$(COMPOSE) ps

logs: ## Follow logs
	$(COMPOSE) logs -f --no-log-prefix --no-color

health: ## /health from inside the container
	$(COMPOSE) exec -T kio12 python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).read().decode())"

down: ## Stop and remove the container (keeps volumes and the external network)
	$(COMPOSE) down
