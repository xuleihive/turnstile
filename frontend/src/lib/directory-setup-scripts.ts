import type { DirectoryConnection } from "../data-sources/apim/api/organization-management"

export type DirectorySetupLanguage = "powershell" | "bash" | "python"

export function directorySetupScript(
  language: DirectorySetupLanguage,
  cloud: DirectoryConnection["cloud"],
  scope: DirectoryConnection["scope"],
): string {
  const environment = {
    public: { graph: "Global", cli: "AzureCloud", url: "https://graph.microsoft.com" },
    usgov: { graph: "USGov", cli: "AzureUSGovernment", url: "https://graph.microsoft.us" },
    china: { graph: "China", cli: "AzureChinaCloud", url: "https://microsoftgraph.chinacloudapi.cn" },
  }[cloud]
  const permissions = scope === "selected_groups"
    ? ["User.Read.All", "GroupMember.Read.All"] : ["User.Read.All"]

  switch (language) {
    case "powershell":
      return `$ErrorActionPreference = 'Stop'
Install-Module Microsoft.Graph.Applications -Scope CurrentUser
Connect-MgGraph -Environment ${environment.graph} -TenantId '<TENANT_ID>' -Scopes 'Application.Read.All', 'AppRoleAssignment.ReadWrite.All'
$graph = Get-MgServicePrincipal -Filter "appId eq '00000003-0000-0000-c000-000000000000'" -Property Id, AppRoles
$identityIds = @('<API_OBJECT_ID>', '<PUBLISHER_OBJECT_ID>')
$permissions = @(${permissions.map(permission => `'${permission}'`).join(", ")})
foreach ($identityId in $identityIds) {
  $assigned = Get-MgServicePrincipalAppRoleAssignment -ServicePrincipalId $identityId -All
  foreach ($permission in $permissions) {
    $role = $graph.AppRoles | Where-Object { $_.Value -eq $permission -and $_.AllowedMemberTypes -contains 'Application' }
    if (-not ($assigned | Where-Object { $_.ResourceId -eq $graph.Id -and $_.AppRoleId -eq $role.Id })) {
      New-MgServicePrincipalAppRoleAssignment -ServicePrincipalId $identityId -BodyParameter @{
        principalId = $identityId; resourceId = $graph.Id; appRoleId = $role.Id
      }
    }
  }
}`
    case "bash":
      return `set -euo pipefail
TENANT_ID='<TENANT_ID>'
API_OBJECT_ID='<API_OBJECT_ID>'
PUBLISHER_OBJECT_ID='<PUBLISHER_OBJECT_ID>'
GRAPH_URL='${environment.url}'
az cloud set --name ${environment.cli}
az login --tenant "$TENANT_ID" --allow-no-subscriptions --output none
graph=$(az ad sp show --id 00000003-0000-0000-c000-000000000000 --output json)
graph_id=$(jq -r '.id' <<< "$graph")
permissions=(${permissions.map(permission => `'${permission}'`).join(" ")})

for identity_id in "$API_OBJECT_ID" "$PUBLISHER_OBJECT_ID"; do
  assigned='[]'
  next="$GRAPH_URL/v1.0/servicePrincipals/$identity_id/appRoleAssignments"
  while [[ -n "$next" ]]; do
    page=$(az rest --method GET --url "$next" --output json)
    assigned=$(jq -c --argjson previous "$assigned" '$previous + .value' <<< "$page")
    next=$(jq -r '."@odata.nextLink" // empty' <<< "$page")
  done
  for permission in "\${permissions[@]}"; do
    role_id=$(jq -r --arg permission "$permission" '.appRoles[] | select(.value == $permission and (.allowedMemberTypes | index("Application"))) | .id' <<< "$graph")
    exists=$(jq -r --arg resource "$graph_id" --arg role "$role_id" 'any(.[]; .resourceId == $resource and .appRoleId == $role)' <<< "$assigned")
    if [[ "$exists" == "false" ]]; then
      body=$(jq -nc --arg principal "$identity_id" --arg resource "$graph_id" --arg role "$role_id" '{principalId: $principal, resourceId: $resource, appRoleId: $role}')
      az rest --method POST --url "$GRAPH_URL/v1.0/servicePrincipals/$identity_id/appRoleAssignments" --body "$body" --output none
    fi
  done
done`
    case "python":
      return `import json
import subprocess

TENANT_ID = "<TENANT_ID>"
IDENTITY_IDS = ["<API_OBJECT_ID>", "<PUBLISHER_OBJECT_ID>"]
GRAPH_URL = "${environment.url}"
PERMISSIONS = ${JSON.stringify(permissions)}

subprocess.run(["az", "cloud", "set", "--name", "${environment.cli}"], check=True)
subprocess.run(
    ["az", "login", "--tenant", TENANT_ID, "--allow-no-subscriptions", "--output", "none"],
    check=True,
)

def az_json(*arguments):
    result = subprocess.run(
        ["az", *arguments, "--output", "json"],
        check=True, stdout=subprocess.PIPE, text=True,
    )
    return json.loads(result.stdout)

graph = az_json("ad", "sp", "show", "--id", "00000003-0000-0000-c000-000000000000")
for identity_id in IDENTITY_IDS:
    assigned = []
    url = f"{GRAPH_URL}/v1.0/servicePrincipals/{identity_id}/appRoleAssignments"
    next_url = url
    while next_url:
        page = az_json("rest", "--method", "GET", "--url", next_url)
        assigned.extend(page["value"])
        next_url = page.get("@odata.nextLink")
    for permission in PERMISSIONS:
        role_id = next(
            role["id"] for role in graph["appRoles"]
            if role["value"] == permission and "Application" in role["allowedMemberTypes"]
        )
        if not any(
            item["resourceId"] == graph["id"] and item["appRoleId"] == role_id
            for item in assigned
        ):
            body = {"principalId": identity_id, "resourceId": graph["id"], "appRoleId": role_id}
            az_json("rest", "--method", "POST", "--url", url, "--body", json.dumps(body))`
  }
}
