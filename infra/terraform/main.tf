resource "azurerm_resource_group" "grid" {
  name     = var.resource_group_name
  location = var.location

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_container_registry" "grid" {
  name                = var.acr_name
  resource_group_name = azurerm_resource_group.grid.name
  location            = var.acr_location
  sku                 = "Basic"
  admin_enabled       = false

  lifecycle {
    prevent_destroy = true
  }
}

# AzAPI exposes per-pool SSH disablement directly in the ARM schema.
# The cluster owns both pools; do not also manage them with azurerm node-pool resources.
resource "azapi_resource" "aks" {
  type      = "Microsoft.ContainerService/managedClusters@2025-10-01"
  name      = var.cluster_name
  parent_id = azurerm_resource_group.grid.id
  location  = var.location

  identity {
    type = "SystemAssigned"
  }

  body = {
    sku = { name = "Base", tier = "Free" }
    properties = {
      dnsPrefix              = var.cluster_name
      kubernetesVersion      = var.kubernetes_version
      nodeResourceGroup      = "${var.resource_group_name}-nodes"
      enableRBAC             = true
      disableLocalAccounts   = false
      apiServerAccessProfile = { authorizedIPRanges = sort(tolist(var.api_server_authorized_ip_ranges)) }
      autoUpgradeProfile     = { upgradeChannel = "none", nodeOSUpgradeChannel = "None" }
      storageProfile         = { diskCSIDriver = { enabled = true }, fileCSIDriver = { enabled = true } }
      networkProfile = {
        networkPlugin     = "azure"
        networkPluginMode = "overlay"
        networkDataplane  = "cilium"
        networkPolicy     = "cilium"
        loadBalancerSku   = "standard"
        outboundType      = "loadBalancer"
        podCidr           = "10.244.0.0/16"
        serviceCidr       = "10.0.0.0/16"
        dnsServiceIP      = "10.0.0.10"
        loadBalancerProfile = {
          managedOutboundIPs = { count = 1 }
        }
      }
      agentPoolProfiles = [
        {
          name                = "system12"
          mode                = "System"
          count               = 1
          vmSize              = "Standard_DS12_v2"
          osType              = "Linux"
          osSKU               = "Ubuntu"
          osDiskSizeGB        = 64
          osDiskType          = "Managed"
          type                = "VirtualMachineScaleSets"
          maxPods             = 60
          orchestratorVersion = var.kubernetes_version
          enableAutoScaling   = false
          enableNodePublicIP  = false
          securityProfile     = { sshAccess = "Disabled" }
        },
        {
          name                = "flinkd11"
          mode                = "User"
          count               = 1
          vmSize              = "Standard_D11_v2"
          osType              = "Linux"
          osSKU               = "Ubuntu"
          osDiskSizeGB        = 64
          osDiskType          = "Managed"
          type                = "VirtualMachineScaleSets"
          maxPods             = 60
          orchestratorVersion = var.kubernetes_version
          enableAutoScaling   = false
          enableNodePublicIP  = false
          securityProfile     = { sshAccess = "Disabled" }
          nodeLabels          = { "grid-role" = "flink" }
          nodeTaints          = ["grid-role=flink:NoSchedule"]
        }
      ]
    }
  }

  response_export_values = [
    "properties.nodeResourceGroup",
    "properties.identityProfile.kubeletidentity.objectId",
  ]

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_role_assignment" "acr_pull" {
  scope                            = azurerm_container_registry.grid.id
  role_definition_name             = "AcrPull"
  principal_id                     = azapi_resource.aks.output.properties.identityProfile.kubeletidentity.objectId
  skip_service_principal_aad_check = true
}

# edge.yaml refers to this exact IP resource name. AKS grants its managed
# control-plane identity network permissions in its own node resource group.
resource "azurerm_public_ip" "ingress" {
  name                = "review-ingress"
  resource_group_name = azapi_resource.aks.output.properties.nodeResourceGroup
  location            = var.location
  allocation_method   = "Static"
  sku                 = "Standard"
  ip_version          = "IPv4"
  domain_name_label   = var.ingress_dns_label

  lifecycle {
    prevent_destroy = true
  }
}
