# ---------------------------------------------------------------------------
# Variables (override on the command line or via .env)
# ---------------------------------------------------------------------------

-include .env

PREFIX          ?= audiohook-poc
# Resource group is configurable: set RG_NAME or AZURE_RESOURCE_GROUP in .env.
RG_NAME         ?= $(or $(AZURE_RESOURCE_GROUP),rg-$(PREFIX))

ACR_NAME        ?=                       # required (globally unique); set in .env
IMAGE_NAME      ?= adapter
MOCK_IMAGE_NAME ?= mock-cognigy
IMAGE_TAG       ?= poc
AZURE_LOCATION  ?= westeurope

PYTHON          ?= python
TF_DIR          := infra

# az CLI: prefer a bundled azure-cli-* in the repo, else PATH.
AZ              := $(firstword $(wildcard azure-cli-*/bin/az.cmd) az)

TF_VARS         := -var="subscription_id=$(AZURE_SUBSCRIPTION_ID)" \
                   -var="resource_group_name=$(RG_NAME)" \
                   -var="prefix=$(PREFIX)" \
                   -var="acr_name=$(ACR_NAME)" \
                   -var="image_name=$(IMAGE_NAME)" \
                   -var="image_tag=$(IMAGE_TAG)" \
                   -var="mock_image_name=$(MOCK_IMAGE_NAME)" \
                   -var="mock_image_tag=$(IMAGE_TAG)" \
                   -var="audiohook_api_key=$(AUDIOHOOK_API_KEY)" \
                   -var="audiohook_client_secret=$(AUDIOHOOK_CLIENT_SECRET)" \
                   -var="elevenlabs_api_key=$(ELEVENLABS_API_KEY)" \
                   -var="transcript_webhook_url=$(TRANSCRIPT_WEBHOOK_URL)" \
                   -var="elevenlabs_language_code=$(ELEVENLABS_LANGUAGE_CODE)"

# App to target for `make logs` (adapter | mock)
APP             ?= adapter

.PHONY: help install fixtures test e2e run \
        build push tf-init tf-plan tf-apply \
        deploy demo-url health logs destroy clean

# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------
help:
	@echo ""
	@echo "  Development"
	@echo "    make install     Install Python deps into a venv"
	@echo "    make fixtures    Generate synthetic WAV test fixtures"
	@echo "    make test        Run unit tests"
	@echo "    make e2e         Run E2E tests"
	@echo "    make run         Run adapter locally on :8080"
	@echo ""
	@echo "  Build (images -> ACR, built remotely by ACR Tasks; no local Docker)"
	@echo "    make build       Build+push adapter AND mock-cognigy images to ACR"
	@echo "    make push        Alias for build (az acr build pushes on success)"
	@echo ""
	@echo "  Deploy (App Service for Containers; two Web Apps on *.azurewebsites.net)"
	@echo "    make tf-plan     terraform plan"
	@echo "    make tf-apply    terraform apply"
	@echo "    make deploy      build + tf-apply; prints the adapter WSS + demo URLs"
	@echo "    make demo-url    print the browser demo-page URL"
	@echo "    make health      curl the adapter /health over https"
	@echo "    make logs        stream logs (APP=adapter | APP=mock)"
	@echo "    make destroy     terraform destroy (removes everything)"
	@echo ""
	@echo "  Set ACR_NAME and secrets (AUDIOHOOK_*/ELEVENLABS_*) in .env first."
	@echo ""

# ---------------------------------------------------------------------------
# Development
# ---------------------------------------------------------------------------
install:
	$(PYTHON) -m venv .venv
	.venv/bin/pip install --upgrade pip
	.venv/bin/pip install -e ".[dev]"

fixtures:
	$(PYTHON) tests/fixtures/generate.py

test: fixtures
	$(PYTHON) -m pytest tests/unit/ -v

e2e: fixtures
	$(PYTHON) -m pytest tests/e2e/ -v -m e2e

run:
	$(PYTHON) -m uvicorn adapter.app:app --reload --port 8080

# ---------------------------------------------------------------------------
# Build both images into ACR (remote build via ACR Tasks — no local Docker).
# ---------------------------------------------------------------------------
build:
	$(AZ) acr build --registry $(ACR_NAME) --image $(IMAGE_NAME):$(IMAGE_TAG) .
	$(AZ) acr build --registry $(ACR_NAME) --image $(MOCK_IMAGE_NAME):$(IMAGE_TAG) mock_cognigy/

push: build

# ---------------------------------------------------------------------------
# Terraform (App Service)
# ---------------------------------------------------------------------------
tf-init:
	cd $(TF_DIR) && terraform init

tf-plan: tf-init
	cd $(TF_DIR) && terraform plan $(TF_VARS)

tf-apply: tf-init
	cd $(TF_DIR) && terraform apply -auto-approve $(TF_VARS)

# ---------------------------------------------------------------------------
# Full deploy: build+push both images, then apply the App Service Terraform.
# ---------------------------------------------------------------------------
deploy: build tf-apply
	@echo ""
	@echo "=== Deployed (App Service: adapter + mock-cognigy) ==="
	@echo "Adapter WSS URL: $$(cd $(TF_DIR) && terraform output -raw adapter_wss_url)"
	@echo "Adapter health : $$(cd $(TF_DIR) && terraform output -raw adapter_health_url)"
	@echo "Demo page URL  : $$(cd $(TF_DIR) && terraform output -raw demo_page_url)"
	@echo ""
	@echo "Open the demo page, then drive the adapter with the stub:"
	@echo "  python -m tests.stub.client \\"
	@echo "    --url $$(cd $(TF_DIR) && terraform output -raw adapter_wss_url) \\"
	@echo "    --audio tests/fixtures/sample_da.wav --language da \\"
	@echo "    --api-key \$$AUDIOHOOK_API_KEY --client-secret \$$AUDIOHOOK_CLIENT_SECRET"

demo-url:
	@cd $(TF_DIR) && terraform output -raw demo_page_url

health:
	@curl -fsS --max-time 15 $$(cd $(TF_DIR) && terraform output -raw adapter_health_url) && echo "  -> 200 OK" \
	  || echo "  -> not healthy yet (App Service container may still be starting)"

# Stream logs for one app: make logs APP=adapter | make logs APP=mock
logs:
	$(AZ) webapp log tail --resource-group $(RG_NAME) \
	  --name $$(cd $(TF_DIR) && terraform output -raw $(APP)_app_name)

destroy:
	cd $(TF_DIR) && terraform destroy -auto-approve $(TF_VARS)

clean:
	find . -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null || true
	find . -name "*.pyc" -delete 2>/dev/null || true
	rm -rf .pytest_cache dist build *.egg-info
