mock_provider "azurerm" {}
mock_provider "azapi" {}

override_resource {
  target          = azapi_resource.aks
  override_during = plan
  values = {
    id = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test/providers/Microsoft.ContainerService/managedClusters/grid-test"
    output = {
      properties = {
        nodeResourceGroup = "rg-test-nodes"
        identityProfile = {
          kubeletidentity = { objectId = "11111111-1111-1111-1111-111111111111" }
        }
      }
    }
  }
}

variables {
  subscription_id                 = "00000000-0000-0000-0000-000000000000"
  resource_group_name             = "rg-test"
  cluster_name                    = "grid-test"
  acr_name                        = "gridtestregistry"
  ingress_dns_label               = "grid-test-host"
  kubernetes_version              = "1.34.12"
  api_server_authorized_ip_ranges = ["198.51.100.10/32"]
}

run "two_node_topology" {
  command = plan

  assert {
    condition = (
      length(azapi_resource.aks.body.properties.agentPoolProfiles) == 2 &&
      azapi_resource.aks.body.properties.agentPoolProfiles[0].vmSize == "Standard_DS12_v2" &&
      azapi_resource.aks.body.properties.agentPoolProfiles[1].vmSize == "Standard_D11_v2" &&
      alltrue([for pool in azapi_resource.aks.body.properties.agentPoolProfiles : pool.count == 1])
    )
    error_message = "The demo needs exactly one system worker and one dedicated Flink worker."
  }

  assert {
    condition = (
      azapi_resource.aks.body.properties.agentPoolProfiles[1].nodeLabels["grid-role"] == "flink" &&
      contains(azapi_resource.aks.body.properties.agentPoolProfiles[1].nodeTaints, "grid-role=flink:NoSchedule")
    )
    error_message = "Flink node placement must match the AKS workload overlay."
  }

  assert {
    condition = (
      azapi_resource.aks.body.properties.networkProfile.networkDataplane == "cilium" &&
      azapi_resource.aks.body.properties.networkProfile.networkPluginMode == "overlay" &&
      alltrue([for pool in azapi_resource.aks.body.properties.agentPoolProfiles : pool.securityProfile.sshAccess == "Disabled"]) &&
      azapi_resource.aks.body.properties.apiServerAccessProfile.authorizedIPRanges == tolist(["198.51.100.10/32"])
    )
    error_message = "Cilium overlay, disabled SSH and explicit workstation API access are required."
  }

  assert {
    condition = (
      azurerm_container_registry.grid.admin_enabled == false &&
      azurerm_role_assignment.acr_pull.role_definition_name == "AcrPull" &&
      azurerm_role_assignment.acr_pull.principal_id == "11111111-1111-1111-1111-111111111111" &&
      azurerm_public_ip.ingress.name == "review-ingress" &&
      azurerm_public_ip.ingress.resource_group_name == "rg-test-nodes"
    )
    error_message = "Image pull identity and ingress placement must connect the Azure resources correctly."
  }
}

run "reject_open_api" {
  command = plan
  variables {
    api_server_authorized_ip_ranges = ["0.0.0.0/0"]
  }
  expect_failures = [var.api_server_authorized_ip_ranges]
}

run "reject_invalid_api_address" {
  command = plan
  variables {
    api_server_authorized_ip_ranges = ["999.1.1.1/32"]
  }
  expect_failures = [var.api_server_authorized_ip_ranges]
}

run "reject_floating_kubernetes_version" {
  command = plan
  variables {
    kubernetes_version = "1.34"
  }
  expect_failures = [var.kubernetes_version]
}
