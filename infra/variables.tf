variable "subscription_id" {
  description = "Azure subscription ID"
  type        = string
}

variable "location" {
  description = "Azure region"
  type        = string
  default     = "westeurope"
}

variable "prefix" {
  description = "Short prefix used in all resource names"
  type        = string
  default     = "audiohook-poc"
}

variable "resource_group_name" {
  description = "Name of the resource group"
  type        = string
  default     = "rg-audiohook-poc"
}

variable "acr_name" {
  description = "Azure Container Registry name (globally unique, lowercase alphanumeric)"
  type        = string
}

# ---- Container images (in ACR) ----

variable "image_name" {
  description = "Adapter image name (without registry prefix)"
  type        = string
  default     = "adapter"
}

variable "image_tag" {
  description = "Adapter image tag"
  type        = string
  default     = "poc"
}

variable "mock_image_name" {
  description = "Mock Cognigy demo image name (without registry prefix)"
  type        = string
  default     = "mock-cognigy"
}

variable "mock_image_tag" {
  description = "Mock Cognigy demo image tag"
  type        = string
  default     = "poc"
}

# ---- App Service plan ----

variable "service_plan_sku" {
  description = "App Service plan SKU. Must be B1 or higher for Always On + WebSockets (not Free/Shared)."
  type        = string
  default     = "B1"
}

# ---- Container ports (become WEBSITES_PORT on each Web App) ----

variable "adapter_port" {
  description = "Port the adapter container listens on (App Service maps 443/80 -> this)."
  type        = number
  default     = 8080
}

variable "mock_port" {
  description = "Port the mock-cognigy container listens on (App Service maps 443/80 -> this)."
  type        = number
  default     = 9000
}

# ---- Secrets (App Service app settings — never committed) ----

variable "audiohook_api_key" {
  description = "AudioHook API key (shared with the Genesys integration)"
  type        = string
  sensitive   = true
}

variable "audiohook_client_secret" {
  description = "AudioHook client secret (base64-encoded HMAC key)"
  type        = string
  sensitive   = true
}

variable "elevenlabs_api_key" {
  description = "ElevenLabs API key"
  type        = string
  sensitive   = true
}

# ---- Adapter behaviour (non-secret) ----

variable "transcript_webhook_url" {
  description = "Override where the adapter POSTs transcripts. Empty = the mock Web App's public URL."
  type        = string
  default     = ""
}

variable "elevenlabs_language_code" {
  description = "Language hint passed to ElevenLabs (e.g. 'da'). Empty = auto-detect."
  type        = string
  default     = ""
}

variable "log_level" {
  description = "Adapter log level"
  type        = string
  default     = "INFO"
}

variable "require_signature" {
  description = "Require HMAC signature on every AudioHook connection"
  type        = bool
  default     = true
}
