variable "project_id" {
  type        = string
  description = "GCP Project ID"
}

variable "region" {
  type        = string
  default     = "europe-west1"
  description = "GCP Region"
}

variable "zone" {
  type        = string
  default     = "b" # The upstream toolkit expects a single letter ('a', 'b', 'c')
  description = "GCP Zone"
}

variable "prefix" {
  type        = string
  default     = "harv-triage"
  description = "Resource name prefix"
}

variable "gemini_api_key" {
  type        = string
  sensitive   = true
  description = "API key for Google Gemini"
}
