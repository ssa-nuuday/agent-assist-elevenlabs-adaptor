output "acr_login_server" {
  description = "ACR login server hostname"
  value       = data.azurerm_container_registry.acr.login_server
}

# ---- Public URLs (all on *.azurewebsites.net, managed TLS) ----

output "adapter_wss_url" {
  description = "AudioHook WSS endpoint. Give this to Genesys / the stub."
  value       = "wss://${azurerm_linux_web_app.adapter.default_hostname}/audiohook"
}

output "adapter_health_url" {
  description = "Adapter HTTPS health endpoint."
  value       = "https://${azurerm_linux_web_app.adapter.default_hostname}/health"
}

output "demo_page_url" {
  description = "Browser URL for the live transcript demo page (mock Cognigy)."
  value       = "https://${azurerm_linux_web_app.mock.default_hostname}/"
}

# ---- App names (for `az webapp log tail`, etc.) ----

output "adapter_app_name" {
  description = "Adapter Web App name"
  value       = azurerm_linux_web_app.adapter.name
}

output "mock_app_name" {
  description = "Mock Cognigy Web App name"
  value       = azurerm_linux_web_app.mock.name
}

output "log_analytics_workspace_id" {
  description = "Log Analytics workspace ID for Kusto queries"
  value       = azurerm_log_analytics_workspace.law.workspace_id
}
