variable "subscription_id" {
  description = "Explicitly approved Azure subscription UUID; authenticate with Azure CLI."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", var.subscription_id))
    error_message = "subscription_id must be a UUID."
  }
}

variable "resource_group_name" {
  description = "Dedicated resource group. Use new authorized names; existing resources require import."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[a-zA-Z0-9_-]{1,80}$", var.resource_group_name))
    error_message = "Use 1-80 letters, digits, underscores or hyphens."
  }
}

variable "cluster_name" {
  description = "AKS cluster name, also used as its DNS prefix."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,52}[a-z0-9]$", var.cluster_name))
    error_message = "Use 3-54 lowercase letters, digits or hyphens, starting with a letter and ending with a letter or digit."
  }
}

variable "acr_name" {
  description = "Globally unique ACR name."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[a-z0-9]{5,50}$", var.acr_name))
    error_message = "ACR requires 5-50 lowercase letters or digits."
  }
}

variable "ingress_dns_label" {
  description = "Regionally unique Azure public-IP DNS label for Caddy HTTPS."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,61}[a-z0-9]$", var.ingress_dns_label))
    error_message = "Use 3-63 lowercase letters, digits or hyphens, starting with a letter and ending with a letter or digit."
  }
}

variable "location" {
  description = "Approved AKS region; matches the recorded demo by default."
  type        = string
  default     = "denmarkeast"
}

variable "acr_location" {
  description = "Approved registry region; the recorded registry is in Canada Central."
  type        = string
  default     = "canadacentral"
}

variable "kubernetes_version" {
  description = "Exact approved AKS patch version. Check regional availability and project compatibility before apply."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", var.kubernetes_version))
    error_message = "Specify an exact major.minor.patch version, not a floating minor or latest."
  }
}

variable "api_server_authorized_ip_ranges" {
  description = "Approved workstation public IPv4 /32 addresses allowed to reach the Kubernetes API."
  type        = set(string)
  nullable    = false
  validation {
    condition = length(var.api_server_authorized_ip_ranges) > 0 && alltrue([
      for cidr in var.api_server_authorized_ip_ranges :
      can(cidrhost(cidr, 0)) && can(regex("^[0-9.]+/32$", cidr))
    ])
    error_message = "Supply at least one valid IPv4 /32. Empty lists and broad network ranges are not permitted."
  }
}
