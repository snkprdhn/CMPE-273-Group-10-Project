terraform {
  required_version = "= 1.13.5"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "= 4.54.0"
    }
    azapi = {
      source  = "Azure/azapi"
      version = "= 2.9.0"
    }
  }
}

provider "azurerm" {
  features {}
  subscription_id                 = var.subscription_id
  resource_provider_registrations = "none"
}

provider "azapi" {
  subscription_id  = var.subscription_id
  enable_preflight = false
}
