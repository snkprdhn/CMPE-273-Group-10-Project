output "resource_group_name" {
  value = azurerm_resource_group.grid.name
}

output "cluster_name" {
  value = azapi_resource.aks.name
}

output "cluster_id" {
  value = azapi_resource.aks.id
}

output "node_resource_group" {
  value = azapi_resource.aks.output.properties.nodeResourceGroup
}

output "registry_login_server" {
  value = azurerm_container_registry.grid.login_server
}

output "ingress_ip" {
  value = azurerm_public_ip.ingress.ip_address
}

output "ingress_host" {
  value = azurerm_public_ip.ingress.fqdn
}

output "public_origin" {
  value = "https://${azurerm_public_ip.ingress.fqdn}"
}
