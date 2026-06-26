# ---------------------------------------------------------------------------
# Existing infra (created out-of-band by the build tooling) — referenced, not
# managed here, so Terraform won't try to recreate them. `make destroy` removes
# only the App Service resources below; use cleanup_adaptr.py to delete the RG.
# ---------------------------------------------------------------------------

data "azurerm_resource_group" "rg" {
  name = var.resource_group_name
}

data "azurerm_container_registry" "acr" {
  name                = var.acr_name
  resource_group_name = var.resource_group_name
}

# ---------------------------------------------------------------------------
# Log Analytics Workspace (App Service diagnostics)
# ---------------------------------------------------------------------------

resource "azurerm_log_analytics_workspace" "law" {
  name                = "${var.prefix}-law"
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = data.azurerm_resource_group.rg.location
  sku                 = "PerGB2018"
  retention_in_days   = 30

  tags = {
    project = var.prefix
  }
}

# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------

locals {
  # Stable, unique-ish suffix (same approach as build tooling) so the
  # globally-unique Web App names don't collide and stay stable across applies.
  suffix           = substr(sha1("${var.subscription_id}-${var.resource_group_name}"), 0, 6)
  adapter_app_name = "${var.prefix}-adapter-${local.suffix}"
  mock_app_name    = "${var.prefix}-mock-${local.suffix}"

  acr_login_server = data.azurerm_container_registry.acr.login_server
  adapter_image    = "${var.image_name}:${var.image_tag}"
  mock_image       = "${var.mock_image_name}:${var.mock_image_tag}"
}

# ---------------------------------------------------------------------------
# App Service plan (Linux). B1+ required for Always On + WebSockets.
# ---------------------------------------------------------------------------

resource "azurerm_service_plan" "plan" {
  name                = "${var.prefix}-plan"
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = data.azurerm_resource_group.rg.location
  os_type             = "Linux"
  sku_name            = var.service_plan_sku

  tags = {
    project = var.prefix
  }
}

# ---------------------------------------------------------------------------
# Mock Cognigy demo UI — Web App (container)
#
# Created first so the adapter can reference its public URL for the webhook.
# Exposes the live transcript page (/), /ws, /transcript on :mock_port.
# ---------------------------------------------------------------------------

resource "azurerm_linux_web_app" "mock" {
  name                = local.mock_app_name
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = azurerm_service_plan.plan.location
  service_plan_id     = azurerm_service_plan.plan.id
  https_only          = true

  site_config {
    always_on          = true
    websockets_enabled = true # the demo page subscribes to /ws

    application_stack {
      docker_image_name        = local.mock_image
      docker_registry_url      = "https://${local.acr_login_server}"
      docker_registry_username = data.azurerm_container_registry.acr.admin_username
      docker_registry_password = data.azurerm_container_registry.acr.admin_password
    }
  }

  app_settings = {
    # WEBSITES_PORT is mandatory for containers — the port the app listens on.
    WEBSITES_PORT                       = tostring(var.mock_port)
    PORT                                = tostring(var.mock_port)
    WEBSITES_ENABLE_APP_SERVICE_STORAGE = "false"
  }

  logs {
    application_logs {
      file_system_level = "Information"
    }
    http_logs {
      file_system {
        retention_in_days = 1
        retention_in_mb   = 35
      }
    }
  }

  tags = {
    project = var.prefix
  }
}

# ---------------------------------------------------------------------------
# Adapter — Web App (container)
#
# The AudioHook server the stub / Genesys connects to over wss://.../audiohook.
# POSTs transcripts to the mock app's PUBLIC https URL (no shared localhost on
# App Service).
# ---------------------------------------------------------------------------

resource "azurerm_linux_web_app" "adapter" {
  name                = local.adapter_app_name
  resource_group_name = data.azurerm_resource_group.rg.name
  location            = azurerm_service_plan.plan.location
  service_plan_id     = azurerm_service_plan.plan.id
  https_only          = true

  site_config {
    always_on          = true
    websockets_enabled = true # inbound AudioHook WSS
    health_check_path  = "/health"

    application_stack {
      docker_image_name        = local.adapter_image
      docker_registry_url      = "https://${local.acr_login_server}"
      docker_registry_username = data.azurerm_container_registry.acr.admin_username
      docker_registry_password = data.azurerm_container_registry.acr.admin_password
    }
  }

  app_settings = {
    WEBSITES_PORT                       = tostring(var.adapter_port)
    PORT                                = tostring(var.adapter_port)
    WEBSITES_ENABLE_APP_SERVICE_STORAGE = "false"

    # Secrets
    AUDIOHOOK_API_KEY       = var.audiohook_api_key
    AUDIOHOOK_CLIENT_SECRET = var.audiohook_client_secret
    ELEVENLABS_API_KEY      = var.elevenlabs_api_key

    # Non-secret config
    ELEVENLABS_LANGUAGE_CODE    = var.elevenlabs_language_code
    LOG_LEVEL                   = var.log_level
    AUDIOHOOK_REQUIRE_SIGNATURE = tostring(var.require_signature)

    # Where transcripts are POSTed: the mock app's public URL (override allowed).
    TRANSCRIPT_WEBHOOK_URL = var.transcript_webhook_url != "" ? var.transcript_webhook_url : "https://${azurerm_linux_web_app.mock.default_hostname}/transcript"
  }

  logs {
    application_logs {
      file_system_level = "Information"
    }
    http_logs {
      file_system {
        retention_in_days = 1
        retention_in_mb   = 35
      }
    }
  }

  tags = {
    project = var.prefix
  }
}

# ---------------------------------------------------------------------------
# Diagnostics -> Log Analytics (both apps)
# ---------------------------------------------------------------------------

resource "azurerm_monitor_diagnostic_setting" "adapter" {
  name                       = "to-law"
  target_resource_id         = azurerm_linux_web_app.adapter.id
  log_analytics_workspace_id = azurerm_log_analytics_workspace.law.id

  enabled_log {
    category = "AppServiceConsoleLogs"
  }
  enabled_log {
    category = "AppServiceHTTPLogs"
  }
  metric {
    category = "AllMetrics"
  }
}

resource "azurerm_monitor_diagnostic_setting" "mock" {
  name                       = "to-law"
  target_resource_id         = azurerm_linux_web_app.mock.id
  log_analytics_workspace_id = azurerm_log_analytics_workspace.law.id

  enabled_log {
    category = "AppServiceConsoleLogs"
  }
  enabled_log {
    category = "AppServiceHTTPLogs"
  }
  metric {
    category = "AllMetrics"
  }
}
