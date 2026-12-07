# Azure infrastructure with Terraform

This configuration provisions the **Azure infrastructure**, matching the recorded
two-worker demo topology. It does not deploy the application, run Helm, build
images, create application Secrets, or migrate databases. No Azure resources have
been created or adopted while developing this configuration.

Resources:

- Dedicated resource group and Basic ACR (admin account disabled).
- Free-tier AKS control plane with a system-assigned identity and Kubernetes RBAC.
- One `system12` worker (`Standard_DS12_v2`, 4 vCPU / 28 GiB) and one `flinkd11`
  worker (`Standard_D11_v2`, 2 vCPU / 14 GiB). Each has a 64 GiB managed OS disk.
- Azure CNI Overlay / Cilium, Standard load balancer with one managed outbound IP,
  restricted API access, disabled node SSH and disabled automatic upgrades/scaling.
- Flink label `grid-role=flink` and taint `grid-role=flink:NoSchedule`, matching
  `infra/aks/kustomization.yaml`.
- `AcrPull` for the kubelet identity, and static Standard IPv4 `review-ingress`
  in the AKS-managed node group, matching `infra/aks/edge.yaml`.

AKS creates its node virtual network and subnet. The existing Kubernetes overlay
owns `grid-ssd`, PVCs and Caddy; Terraform does not duplicate those resources.
AzAPI manages the cluster and both pools as a single ARM resource so SSH can be
explicitly disabled in the API body. Do not add another Terraform resource to
manage either of those pools independently.

## Prerequisites and local validation

Use Terraform **1.13.5**, AzureRM **4.54.0**, AzAPI **2.9.0** and the checked-in
provider lock. These are explicit configuration pins, not a latest/security claim.
Install the Terraform CLI into `.venv/bin`, not globally. Authenticate with Azure
CLI; no passwords, client secrets, kubeconfig contents or private keys belong in
these files. See the [AKS runbook](../aks/AGENT_RUNBOOK.md).

From the repository root:

```sh
.venv/bin/terraform -chdir=infra/terraform init -backend=false
.venv/bin/terraform -chdir=infra/terraform fmt -check
.venv/bin/terraform -chdir=infra/terraform validate
.venv/bin/terraform -chdir=infra/terraform test
```

The tests use mock providers and do not call Azure. Initialization downloads
providers but does not provision Azure resources. Provider auto-registration is
disabled. An owner must register required Azure resource providers beforehand.

## Provision a separately authorized environment

The existing student cluster already consumes its recorded six-vCPU regional
quota. A second copy cannot fit alongside it in that quota. Confirm owner
authorization, subscription, spending limit **On**, remaining student credit,
regional/family quota, SKU availability, exact supported Kubernetes patch version,
and the full two-node cost estimate before any real apply. Historical one-node
pricing does not establish this configuration's cost. This configuration does not
set the Azure subscription spending limit or enforce a dollar budget.

```sh
cp infra/terraform/terraform.tfvars.example infra/terraform/terraform.tfvars
```

Edit the ignored file: choose approved names and subscription, unique registry and
DNS label, an available exact Kubernetes patch, and the workstation's public
IPv4 `/32`. The example version is historical and its IP is a documentation-only
address. Terraform validates shape; it does not verify quota, price, name
availability, subscription spending policy, or regional Kubernetes availability.

With approved inputs, run these stages separately:

```sh
az login
az account set --subscription YOUR_APPROVED_SUBSCRIPTION_ID
.venv/bin/terraform -chdir=infra/terraform init
.venv/bin/terraform -chdir=infra/terraform plan -out=tfplan
# Review the exact saved plan before this command, which changes Azure resources.
.venv/bin/terraform -chdir=infra/terraform apply tfplan
.venv/bin/terraform -chdir=infra/terraform output
```

Local state and plans are ignored and can contain sensitive infrastructure data.
Keep private backups outside Git. This module uses local state by default; do not
run concurrent applies or distribute state casually. A shared remote backend with
access control and locking must be configured before multi-operator use. A saved
plan applies without a second interactive confirmation.

After provisioning, retrieve credentials into a **separate**, ignored kubeconfig:

```sh
mkdir -p .tools/aks-sandbox
umask 077
az aks get-credentials --resource-group YOUR_APPROVED_GROUP \
  --name YOUR_APPROVED_CLUSTER --file .tools/aks-sandbox/kubeconfig \
  --context YOUR_APPROVED_CLUSTER
chmod 600 .tools/aks-sandbox/kubeconfig
```

Then build and publish AMD64 images by digest and install/deploy dependencies and
workloads using the runbook. Adapt its target names and public hostname first;
`tools.aks_review` still requires exactly one node, while `tools.aks_demo` and
`tools.demo_check` target the existing professor deployment. They are **not** a
ready-made bootstrap path for this new two-node environment. New-host UI URLs,
endpoint ConfigMap, credentials, image inventory and checks must also be adapted.
There is no claim of a complete one-command application deployment here.

At the six-vCPU ceiling, node rotations/upgrades may need additional quota or an
explicitly planned disruptive procedure. Disabling automatic upgrades is the demo
baseline, not a long-term patching policy.

## Existing infrastructure and deletion

Do not apply this configuration to the professor cluster as a bootstrap shortcut.
To adopt existing infrastructure, inspect its exact settings, back up state and
application data, then import all matching resources into a dedicated state:

```sh
.venv/bin/terraform -chdir=infra/terraform import azurerm_resource_group.grid GROUP_RESOURCE_ID
.venv/bin/terraform -chdir=infra/terraform import azurerm_container_registry.grid ACR_RESOURCE_ID
.venv/bin/terraform -chdir=infra/terraform import azapi_resource.aks AKS_RESOURCE_ID
.venv/bin/terraform -chdir=infra/terraform import azurerm_public_ip.ingress INGRESS_IP_RESOURCE_ID
.venv/bin/terraform -chdir=infra/terraform import azurerm_role_assignment.acr_pull ACR_PULL_ASSIGNMENT_RESOURCE_ID
```

The cluster import includes its pool profiles. The actual existing node resource
group, pool OS/disk/network settings and other values may differ; reconcile the
configuration to those values before apply. An import only establishes ownership;
it does not prove the next plan is safe. Do not apply a replacement or pool-change
plan during the active demo.

Critical resources have Terraform `prevent_destroy`. Deliberate teardown needs
owner authorization and reviewed removal of those guards. This is a Terraform
guard, not an Azure resource lock. Deleting AKS also affects the managed node group
and workload disks. Preserve approved data backups and verify all billable
resources after an authorized teardown.

## References

- [AKS topology](../../docs/MASTER_GUIDE.md)
- [Azure managed-cluster API](https://learn.microsoft.com/en-us/azure/templates/microsoft.containerservice/2025-10-01/managedclusters)
- [AzAPI resource](https://registry.terraform.io/providers/Azure/azapi/2.9.0/docs/resources/resource)
