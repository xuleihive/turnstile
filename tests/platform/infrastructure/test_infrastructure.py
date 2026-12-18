from __future__ import annotations

import json
from xml.etree import ElementTree

from tests.support.paths import REPOSITORY_ROOT

ROOT = REPOSITORY_ROOT
MAIN = (ROOT / "infra/main.bicep").read_text(encoding="utf-8")
DATA_PLANE = (ROOT / "infra/modules/data-plane.bicep").read_text(encoding="utf-8")
NETWORK = (ROOT / "infra/modules/platform-network.bicep").read_text(encoding="utf-8")
APIM_SERVICE = (ROOT / "infra/modules/apim-service.bicep").read_text(encoding="utf-8")
APIM_INTEGRATION = (ROOT / "infra/modules/apim-integration.bicep").read_text(
    encoding="utf-8"
)
CONTROL_PLANE = (ROOT / "infra/modules/control-plane-function.bicep").read_text(
    encoding="utf-8"
)
OBSERVER_APP = (ROOT / "infra/envoy-cache-adapter/app.bicep").read_text(
    encoding="utf-8"
)
OBSERVER_MAIN = (ROOT / "infra/envoy-cache-adapter/main.bicep").read_text(
    encoding="utf-8"
)
CONTROL_PLANE_APIM_RBAC = (
    ROOT / "infra/modules/control-plane-apim-rbac.bicep"
).read_text(encoding="utf-8")
CONTROL_PLANE_APIM_BASE_ACTIONS = CONTROL_PLANE_APIM_RBAC.split(
    "actions: concat([", 1,
)[1].split("], oauthActions", 1)[0]
APPLICATION_KEY_MANAGEMENT_RBAC = (
    ROOT / "infra/modules/application-key-management-rbac.bicep"
).read_text(encoding="utf-8")
INITIAL_SCHEMA = (ROOT / "migrations/001_initial_schema.up.sql").read_text(
    encoding="utf-8"
)
PARAMETERS = json.loads(
    (ROOT / "infra/main.parameters.example.json").read_text(encoding="utf-8")
)["parameters"]


def test_self_hosted_access_is_opt_in_and_separates_creation_from_tokens() -> None:
    wrapper = (ROOT / "infra/self-hosted-gateway-access.bicep").read_text()
    access = (ROOT / "infra/modules/self-hosted-gateway-rbac.bicep").read_text()
    assert "targetScope = 'subscription'" in wrapper
    assert "scope: apimResourceGroup" in wrapper
    assert "self-hosted-gateway-rbac" not in MAIN
    assert access.count("scope: apim\n") == 2
    for action in ("gateways/write", "gateways/apis/write", "gateways/generateToken/action"):
        assert f"Microsoft.ApiManagement/service/{action}" in access
        assert f"Microsoft.ApiManagement/service/{action}" not in CONTROL_PLANE_APIM_RBAC
    provisioner, bootstrap = access.split("resource bootstrapRole", 1)
    assert "generateToken" not in provisioner
    assert "Microsoft.Authorization/permissions/read" in bootstrap
    assert "gateways/write" not in bootstrap and "gateways/apis/write" not in bootstrap
    assert all(value not in access for value in ("listSecrets", "listKeys", "/delete", "'*'"))


def test_main_creates_the_platform_resource_group_and_apim() -> None:
    assert "targetScope = 'subscription'" in MAIN
    assert "resource platformResourceGroup" in MAIN
    assert "module apim 'modules/apim-service.bicep'" in MAIN
    assert "scope: platformResourceGroup" in MAIN
    assert "type: 'SystemAssigned'" in APIM_SERVICE
    assert "publisherEmail: publisherEmail" in APIM_SERVICE


def test_new_apim_defaults_to_standard_v2() -> None:
    assert "param apimSkuName string = 'StandardV2'" in MAIN
    assert PARAMETERS["apimSkuName"]["value"] == "StandardV2"


def test_fresh_apim_private_egress_is_bound_once_before_the_data_plane() -> None:
    data_plane = MAIN.split("module dataPlane ", 1)[1].split("module apimIntegration ", 1)[0]
    initial = MAIN.split("module apim 'modules/apim-service.bicep'", 1)[1].split(
        "var effectiveApimName", 1,
    )[0]
    assert "if (provisionApimService)" in initial
    assert "dataPlane.outputs" not in initial
    assert "outboundSubnetResourceId: platformNetwork.outputs.apimSubnetId" in initial
    assert "module apimOutboundNetwork " not in MAIN
    assert "virtualNetworkName: platformNetwork.outputs.virtualNetworkName" in data_plane
    assert "virtualNetworkType: 'External'" in APIM_SERVICE
    assert "subnetResourceId: outboundSubnetResourceId" in APIM_SERVICE
    assert "empty(outboundSubnetResourceId) ? {}" in APIM_SERVICE


def test_apim_outbound_subnet_preserves_private_dns_and_storage_restrictions() -> None:
    import re
    from ipaddress import ip_network

    subnet = NETWORK.split("], apimOutboundIntegration ? [", 1)[1].split(
        "] : [], apimVirtualNetworkInjection", 1,
    )[0]
    assert "name: 'snet-apim-outbound'" in subnet
    assert "addressPrefix: '10.42.3.96/27'" in subnet
    assert "serviceName: 'Microsoft.Web/serverFarms'" in subnet
    assert "id: apimOutboundSecurityGroup!.id" in subnet
    network = ip_network("10.42.3.96/27")
    for prefix in re.findall(r"addressPrefix: '([^']+)'", NETWORK):
        if prefix != str(network):
            assert not network.overlaps(ip_network(prefix))
    nsg = NETWORK.split("resource apimOutboundSecurityGroup ", 1)[1].split(
        "resource apimInjectionSecurityGroup ", 1,
    )[0]
    assert "if (apimOutboundIntegration)" in nsg
    assert nsg.count("name: '") == 2
    assert "name: 'allow-key-vault-outbound'" in nsg
    assert "direction: 'Outbound'" in nsg
    assert "destinationAddressPrefix: 'AzureKeyVault'" in nsg
    assert "destinationPortRange: '443'" in nsg
    dns = DATA_PLANE.split("resource tablePrivateDnsLink ", 1)[1].split("resource ", 1)[0]
    assert "id: virtualNetwork.id" in dns
    ledger = DATA_PLANE.split("resource ledgerStorage ", 1)[1].split(
        "resource ledgerTableService", 1,
    )[0]
    for restriction in (
        "allowSharedKeyAccess: false", "defaultAction: 'Deny'", "ipRules: []",
        "virtualNetworkRules: []",
    ):
        assert restriction in ledger


def test_developer_apim_is_injected_into_an_undelegated_platform_subnet() -> None:
    import re
    from ipaddress import IPv4Network, ip_network

    assert "'BasicV2'" not in MAIN
    assert "'BasicV2'" not in APIM_SERVICE
    nsg = NETWORK.split("resource apimInjectionSecurityGroup ", 1)[1].split(
        "// One owner", 1,
    )[0]
    assert "if (apimVirtualNetworkInjection)" in nsg
    assert re.findall(
        r"direction: '(\w+)'\s+access: '(\w+)'\s+protocol: '(\w+)'\s+"
        r"sourceAddressPrefix: '([^']+)'\s+sourcePortRange: '\*'\s+"
        r"destinationAddressPrefix: '([^']+)'\s+destinationPortRange: '(\d+)'",
        nsg,
    ) == [
        ("Inbound", "Allow", "Tcp", "Internet", "10.42.4.0/27", "443"),
        ("Inbound", "Allow", "Tcp", "ApiManagement", "10.42.4.0/27", "3443"),
        ("Inbound", "Allow", "Tcp", "AzureLoadBalancer", "10.42.4.0/27", "6390"),
    ]
    assert nsg.count("direction: ") == 3
    subnet = NETWORK.split("] : [], apimVirtualNetworkInjection ? [", 1)[1]
    assert "addressPrefix: '10.42.4.0/27'" in subnet
    assert "id: apimInjectionSecurityGroup!.id" in subnet
    assert "delegations" not in subnet
    network = IPv4Network("10.42.4.0/27")
    assert network.subnet_of(IPv4Network("10.42.0.0/16"))
    for prefix in re.findall(r"addressPrefix: '([^']+)'", NETWORK):
        if prefix != str(network):
            assert not network.overlaps(ip_network(prefix))
    assert "virtualNetworkType: 'External'" in APIM_SERVICE
    assert "publicIpAddressId" not in APIM_SERVICE


def test_apim_exposes_the_turnstile_gateway_path() -> None:
    assert "param apimApiId string = 'turnstile-llm'" in MAIN
    assert "param gatewayApiRelativePath string = 'turnstile/llm'" in MAIN
    assert "name: apiId" in APIM_INTEGRATION
    assert "displayName: '${apiId} | Turnstile AI Gateway'" in APIM_INTEGRATION
    assert "param apiPath string" in APIM_INTEGRATION
    assert "path: apiPath" in APIM_INTEGRATION
    assert "path: 'finops/llm'" not in APIM_INTEGRATION


def test_fresh_apim_precreates_a_fail_closed_image_operation() -> None:
    operation = APIM_INTEGRATION.split("resource imagesGenerationsOperation ", 1)[1].split(
        "\nresource ", 1
    )[0]
    for declaration in (
        "parent: api", "name: 'images-generations'", "method: 'POST'",
        "urlTemplate: '/images/generations'", "templateParameters: []",
    ):
        assert declaration in operation
    policy_resource = APIM_INTEGRATION.split(
        "resource imagesGenerationsOperationPolicy ", 1
    )[1].split("\nresource ", 1)[0]
    assert "parent: imagesGenerationsOperation" in policy_resource
    assert "loadTextContent('../policies/provider-neutral-images-policy.xml')" in policy_resource
    policy = ElementTree.parse(ROOT / "infra/policies/provider-neutral-images-policy.xml")
    assert policy.find("./inbound/base") is not None
    selected_model = policy.find("./inbound/set-variable")
    assert selected_model is not None
    assert selected_model.attrib == {
        "name": "selectedModelKnown", "value": "@(false)",
    }
    denial = policy.find("./inbound/return-response")
    assert denial is not None
    response_status = denial.find("set-status")
    assert response_status is not None and response_status.get("code") == "400"
    body = json.loads(denial.findtext("set-body", ""))
    assert body["error"]["code"] == "image_model_not_published"
    assert policy.find(".//send-request") is None
    assert policy.find(".//forward-request") is None
    assert (
        "Microsoft.ApiManagement/service/apis/operations/write"
        not in CONTROL_PLANE_APIM_BASE_ACTIONS
    )


def test_incremental_apim_template_only_prepares_and_promotes_existing_api_revisions() -> None:
    root = (ROOT / "infra/apim-upgrade.bicep").read_text()
    module = (ROOT / "infra/modules/apim-upgrade.bicep").read_text()
    assert "targetScope = 'subscription'" in root
    assert "name: 'apim-image-upgrade-${uniqueString(apimName, apiId, revision, stage)}'" in root
    assert "scope: resourceGroup(apimResourceGroupName)" in root
    assert "sourceApiId: '${api.id};rev=${sourceRevision}'" in module
    assert "stage == 'prepare' && initializeImagePolicy" in module
    assert "stage == 'promote'" in module
    assert "loadTextContent('../policies/provider-neutral-images-policy.xml')" in module
    assert "apiId: '${api.id};rev=${revision}'" in module
    for resource in ("Microsoft.Authorization", "resourceGroups@", "namedValues@", "products@"):
        assert resource not in root + module
    assert "Microsoft.ApiManagement/service@2024-05-01' existing" in module
    assert "Microsoft.ApiManagement/service/apis@2024-05-01' existing" in module


def test_fixed_program_uses_xml_format_for_serialized_policies() -> None:
    module = (ROOT / "infra/modules/apim-upgrade.bicep").read_text()
    operation = module.split("resource fixedOperationPolicy", 1)[1].split("resource parent", 1)[0]
    parent = module.split("resource parent", 1)[1].split("resource promotion", 1)[0]
    assert "format: 'xml'" in operation
    assert "format: empty(fixedOperations) ? 'rawxml' : 'xml'" in parent


def test_shared_apim_resources_are_environment_isolated() -> None:
    for parameter, resource_name in (
        ("apiId", "apiId"),
        ("productId", "productId"),
        ("dashboardSubscriptionId", "dashboardSubscriptionId"),
        ("probeSubscriptionId", "probeSubscriptionId"),
        ("appInsightsLoggerId", "appInsightsLoggerId"),
        ("eventHubLoggerId", "eventHubLoggerId"),
        ("diagnosticSettingName", "diagnosticSettingName"),
    ):
        assert f"param {parameter} string" in APIM_INTEGRATION
        assert f"name: {resource_name}" in APIM_INTEGRATION

    assert "displayName: '${apiId} | Turnstile AI Gateway'" in APIM_INTEGRATION
    assert "displayName: '${productId} | Turnstile AI'" in APIM_INTEGRATION
    assert "param existingApimResourceGroupName string = ''" in MAIN
    assert "resource effectiveApimResourceGroup" not in MAIN
    assert MAIN.count("scope: resourceGroup(effectiveApimResourceGroupName)") == 5


def test_fresh_apim_creates_its_azure_monitor_logger() -> None:
    assert (
        "resource azureMonitorLogger 'Microsoft.ApiManagement/service/loggers@"
        in APIM_INTEGRATION
    )
    assert "name: 'azuremonitor'" in APIM_INTEGRATION
    assert "loggerType: 'azureMonitor'" in APIM_INTEGRATION
    assert "loggerId: azureMonitorLogger.id" in APIM_INTEGRATION
    logger = APIM_INTEGRATION.split("resource azureMonitorLogger", 1)[1].split(
        "resource llmDiagnostics", 1
    )[0]
    assert "credentials:" not in logger


def test_employee_token_policy_defaults_to_the_login_tenant_and_client() -> None:
    assert "param employeeTenantId string = subscription().tenantId" in MAIN
    assert "param employeeClientId string = entraClientId" in MAIN
    assert "param employeeAudience string = entraClientId" in MAIN


def test_employee_token_policy_is_disabled_without_entra_configuration() -> None:
    assert PARAMETERS["entraClientId"]["value"] == ""
    assert (
        "var employeeTokenEnabled = !empty(trim(employeeClientId)) "
        "&& !empty(trim(employeeAudience))"
    ) in APIM_INTEGRATION
    assert "employeeTokenEnabled ? 'true' : 'false'" in APIM_INTEGRATION
    assert "employeeTokenEnabled ? trim(employeeClientId)" in APIM_INTEGRATION
    assert "employeeTokenEnabled ? trim(employeeAudience)" in APIM_INTEGRATION
    assert "@(__EMPLOYEE_TOKEN_ENABLED__ &amp;&amp;" in (
        ROOT / "infra/policies/foundry-finops-policy.xml"
    ).read_text(encoding="utf-8")


def test_templates_create_platform_resources_without_foundry_projects_or_models() -> None:
    for resource in (
        "Microsoft.DBforPostgreSQL/flexibleServers@",
        "Microsoft.EventHub/namespaces@",
        "Microsoft.Storage/storageAccounts@",
        "Microsoft.KeyVault/vaults@",
        "Microsoft.Insights/components@",
        "Microsoft.Web/sites@",
    ):
        assert resource in DATA_PLANE
    combined = MAIN + DATA_PLANE + APIM_SERVICE + CONTROL_PLANE
    assert "Microsoft.CognitiveServices/accounts/projects" not in combined
    assert "Microsoft.CognitiveServices/accounts/deployments" not in combined


def test_ledger_sync_failures_alert_the_owner() -> None:
    telemetry = (ROOT / "functions/telemetry/function_app.py").read_text(encoding="utf-8")
    head, timer_function, _ = telemetry.partition("\ndef sync_budget_ledger(")
    timer = head.rsplit("@app.timer_trigger(", 1)[1]
    alert = DATA_PLANE.split("resource ledgerSyncAlert", 1)[1].split("\nresource ", 1)[0]
    group = DATA_PLANE.split("resource operatorActionGroup", 1)[1].split("\nresource ", 1)[0]

    assert timer_function and 'schedule="0 */5 * * * *"' in timer
    assert (
        "query: 'requests | where name == \"sync_budget_ledger\" | summarize failed = "
        "countif(success == false), succeeded = countif(success == true) | where failed > 0 "
        "and succeeded == 0'"
    ) in alert
    assert "windowSize: 'PT30M'" in alert
    assert "scopes: [\n      appInsights.id\n    ]" in alert
    assert "actionGroups: [\n        operatorActionGroup.id\n      ]" in alert
    assert "emailAddress: bootstrapOwnerEmail" in group


def test_api_python_path_contains_package_root_and_prebuilt_dependencies() -> None:
    assert (
        "{ name: 'PYTHONPATH', value: "
        "'/home/site/wwwroot:/home/site/wwwroot/.python_packages/lib/site-packages' }"
        in DATA_PLANE
    )


def test_functions_use_separate_flex_consumption_plans() -> None:
    telemetry = DATA_PLANE.split("resource functionApp", 1)[1].split(
        "resource functionStorageBlobOwner", 1
    )[0]
    control = CONTROL_PLANE.split("resource functionApp", 1)[1].split(
        "resource keyVault", 1
    )[0]

    assert "serverFarmId: apiPlan.id" in DATA_PLANE
    assert "serverFarmId: telemetryPlan.id" in telemetry
    assert "serverFarmId: plan.id" in control
    assert DATA_PLANE.count("tier: 'FlexConsumption'") == 1
    assert CONTROL_PLANE.count("tier: 'FlexConsumption'") == 1
    assert "name: 'FC1'" in DATA_PLANE
    assert "name: 'FC1'" in CONTROL_PLANE
    for template in (telemetry, control):
        assert "functionAppConfig:" in template
        assert "instanceMemoryMB: 2048" in template
        assert "maximumInstanceCount: 100" in template
        assert "name: 'python'" in template
        assert "version: '3.11'" in template
        assert "type: 'SystemAssignedIdentity'" in template
        for incompatible in (
            "alwaysOn:",
            "linuxFxVersion:",
            "vnetRouteAllEnabled:",
            "WEBSITE_RUN_FROM_PACKAGE",
            "WEBSITES_CONTAINER_START_TIME_LIMIT",
            "SCM_DO_BUILD_DURING_DEPLOYMENT",
            "FUNCTIONS_WORKER_RUNTIME",
        ):
            assert incompatible not in template


def test_observer_plan_defers_sku_and_capacity_limits_to_azure() -> None:
    assert "param appServicePlanSkuName string = 'P0v3'" in OBSERVER_APP
    assert "param appServicePlanWorkerCount int = 1" in OBSERVER_APP
    assert "name: appServicePlanSkuName" in OBSERVER_APP
    assert "tier:" not in OBSERVER_APP
    for template in (OBSERVER_APP, OBSERVER_MAIN):
        assert "@allowed(" not in template
        assert "@maxValue(30)" not in template
    assert "capacity: appServicePlanWorkerCount" in OBSERVER_APP
    assert "appServicePlanSkuName: appServicePlanSkuName" in OBSERVER_MAIN
    assert "appServicePlanWorkerCount: appServicePlanWorkerCount" in OBSERVER_MAIN
    compiled = json.loads((ROOT / "infra/envoy-cache-adapter/main.json").read_text())
    app = next(resource["properties"]["template"] for resource in compiled["resources"]
               if "appServicePlanSkuName" in resource.get("properties", {}).get(
                   "template", {},
               ).get("parameters", {}))
    for template in (compiled, app):
        sku = template["parameters"]["appServicePlanSkuName"]
        workers = template["parameters"]["appServicePlanWorkerCount"]
        assert sku["defaultValue"] == "P0v3" and "allowedValues" not in sku
        assert workers["defaultValue"] == 1 and workers["minValue"] == 1
        assert "maxValue" not in workers
    plan = next(resource for resource in app["resources"]
                if resource["type"] == "Microsoft.Web/serverfarms")
    assert "tier" not in plan["sku"]


def test_flex_functions_have_isolated_network_and_deployment_storage() -> None:
    assert "addressPrefix: '10.42.3.0/27'" in NETWORK
    assert "addressPrefix: '10.42.3.32/27'" in NETWORK
    assert NETWORK.count("serviceName: 'Microsoft.App/environments'") == 2
    assert "var telemetryDeploymentContainerName = 'deploy-telemetry'" in DATA_PLANE
    assert "name: telemetryDeploymentContainerName" in DATA_PLANE
    assert "var deploymentContainerName = 'deploy-control-plane'" in CONTROL_PLANE
    assert "name: deploymentContainerName" in CONTROL_PLANE
    assert "resource functionVnetIntegration 'Microsoft.Web/sites/networkConfig@" in (
        DATA_PLANE
    )
    assert "resource functionVnetIntegration 'Microsoft.Web/sites/networkConfig@" in (
        CONTROL_PLANE
    )


def test_public_runtime_resources_are_exempt_from_network_modify_policy() -> None:
    for template, resource_name in (
        (DATA_PLANE, "ledgerStorage"),
        (DATA_PLANE, "api"),
        (DATA_PLANE, "functionApp"),
        (CONTROL_PLANE, "functionApp"),
        (OBSERVER_APP, "webApp"),
    ):
        resource = template.split(f"resource {resource_name} ", 1)[1].split(
            "\nresource ", 1
        )[0]
        assert "SecurityControl: 'Ignore'" in resource
        assert "publicNetworkAccess: 'Enabled'" in resource


def test_new_directory_installation_binds_personal_client_to_its_own_api() -> None:
    assert (
        "{ name: 'CLIENT_USER_ENABLED', value: string(directoryEmptyInitializationAllowed) }"
        in DATA_PLANE
    )
    assert (
        "{ name: 'CLIENT_PLATFORM_ORIGIN', value: 'https://${apiName}.azurewebsites.net' }"
        in DATA_PLANE
    )
    assert "param directoryEmptyInitializationAllowed bool = false" in MAIN
    assert (
        "{ name: 'CLIENT_GATEWAY_ENABLED', value: string(directoryEmptyInitializationAllowed) }"
        in DATA_PLANE
    )
    assert (
        "{ name: 'CLIENT_GATEWAY_ISSUER', value: directoryEmptyInitializationAllowed ? "
        "'https://${apiName}.azurewebsites.net' : '' }" in DATA_PLANE
    )
    assert "param clientGatewayJwtOnlyEnabled bool = false" in MAIN
    assert "clientGatewayJwtOnlyEnabled: clientGatewayJwtOnlyEnabled" in MAIN
    assert (
        "{ name: 'CLIENT_GATEWAY_JWT_ONLY_ENABLED', value: string(clientGatewayJwtOnlyEnabled) }"
        in DATA_PLANE
    )


def test_vnet_subnets_have_one_owner_before_apim_and_runtime_creation() -> None:
    assert "module platformNetwork 'modules/platform-network.bicep'" in MAIN
    network_module = MAIN.split("module platformNetwork ", 1)[1].split("module apim ", 1)[0]
    assert " = if " not in network_module
    assert "provisionApimNetwork: provisionApimService" in network_module
    assert "outboundSubnetResourceId: platformNetwork.outputs.apimSubnetId" in MAIN
    assert "subnets: concat([" in NETWORK
    for name in ("snet-flex-telemetry", "snet-flex-control", "snet-private-endpoints",
                 "snet-api", "snet-apim-outbound", "snet-apim-injection"):
        assert f"name: '{name}'" in NETWORK
    assert "snet-apim-ledger" not in NETWORK
    assert "virtualNetworkType: 'External'" in APIM_SERVICE
    assert "subnetResourceId: outboundSubnetResourceId" in APIM_SERVICE
    assert "'BasicV2'" not in MAIN + APIM_SERVICE
    for resource in (
        "virtualNetwork", "telemetryFunctionSubnet", "privateEndpointSubnet", "apiSubnet",
    ):
        declaration = DATA_PLANE.split(f"resource {resource} ", 1)[1].split("\nresource ", 1)[0]
        assert " existing = " in declaration
        assert "properties:" not in declaration


def test_telemetry_host_storage_is_fully_reachable_over_private_links() -> None:
    for service in ("blob", "queue", "table"):
        assert f"privatelink.{service}.${{environment().suffixes.storage}}" in DATA_PLANE
        assert f"name: 'pe-${{storageName}}-{service}'" in DATA_PLANE
        assert f"'{service}'" in DATA_PLANE
    for setting in (
        "AzureWebJobsStorage__blobServiceUri",
        "AzureWebJobsStorage__queueServiceUri",
        "AzureWebJobsStorage__tableServiceUri",
    ):
        assert setting in DATA_PLANE
    assert "resource functionStorageQueueContributor" in DATA_PLANE
    assert "resource functionStorageTableContributor" in DATA_PLANE


def test_control_plane_host_storage_uses_private_links_for_new_and_existing_installs() -> None:
    storage = CONTROL_PLANE.split("resource storage ", 1)[1].split(
        "module storagePrivateNetwork", 1
    )[0]
    assert "publicNetworkAccess: 'Disabled'" in storage
    assert "allowSharedKeyAccess: false" in storage
    assert "defaultAction: 'Deny'" in storage
    assert "bypass: 'None'" in storage
    assert "SecurityControl" not in storage
    assert "module storagePrivateNetwork 'storage-private-endpoints.bicep'" in CONTROL_PLANE
    assert "storageAccountName: storage.name" in CONTROL_PLANE
    function_app = CONTROL_PLANE.split("resource functionApp ", 1)[1].split(
        "resource functionVnetIntegration", 1
    )[0]
    assert "dependsOn: [\n    storagePrivateNetwork\n  ]" in function_app
    network = (ROOT / "infra/modules/storage-private-endpoints.bicep").read_text()
    upgrade = (ROOT / "infra/control-plane-storage-network-upgrade.bicep").read_text()
    for service in ("blob", "queue", "table"):
        assert f"'{service}'" in network
    assert "privateLinkServiceId: storage.id" in network
    assert "privateDnsZoneId: privateDnsZones[index].id" in network
    assert "name: 'privatelink.${service}.${environment().suffixes.storage}'" in network
    assert "parent: privateEndpoints[index]" in network
    assert "name: 'pe-${storageAccountName}-${service}'" in network
    assert "storageAccounts@2023-05-01' existing" in network
    assert "virtualNetworks@2024-05-01' existing" in network
    assert "subnets@2024-05-01' existing" in network
    assert "privateDnsZones@2024-06-01' existing" in network
    assert "targetScope = 'subscription'" in upgrade
    assert "'modules/storage-private-endpoints.bicep'" in upgrade
    assert "scope: resourceGroup(resourceGroupName)" in upgrade
    for forbidden in ("Microsoft.Web/sites", "Microsoft.Authorization", "listKeys("):
        assert forbidden not in network + upgrade


def test_api_and_apim_share_the_same_gateway_path() -> None:
    assert "param gatewayApiRelativePath string = 'turnstile/llm'" in MAIN
    assert (
        "var effectiveGatewayApiPath = "
        "'${effectiveApimGatewayUrl}/${gatewayApiRelativePath}'"
        in MAIN
    )
    assert "apimGatewayUrl: effectiveGatewayApiPath" in MAIN
    assert "apimApiId: apimApiId" in MAIN
    assert "apiPath: gatewayApiRelativePath" in MAIN
    assert "{ name: 'APIM_GATEWAY_URL', value: apimGatewayUrl }" in DATA_PLANE
    assert (
        "{ name: 'APIM_DASHBOARD_SUBSCRIPTION_KEY', value: apimSubscriptionKey }"
        in DATA_PLANE
    )
    assert "path: apiPath" in APIM_INTEGRATION


def test_api_bootstraps_initial_owner_between_migration_and_startup() -> None:
    assert (
        "appCommandLine: 'python -m backend.migrate && python -m backend.bootstrap "
        "&& python -m uvicorn backend.api:app"
        in DATA_PLANE
    )
    assert "{ name: 'BOOTSTRAP_OWNER_EMAIL', value: bootstrapOwnerEmail }" in DATA_PLANE
    assert (
        "{ name: 'BOOTSTRAP_OWNER_PASSWORD_HASH', value: bootstrapOwnerPasswordHash }"
        in DATA_PLANE
    )


def test_collapsed_migration_restores_search_path_after_pg_dump() -> None:
    dump_end, historical_migrations = INITIAL_SCHEMA.split(
        "-- Integrated from historical migration 041_pinned_report_layout.up.sql.", 1
    )
    assert "SELECT pg_catalog.set_config('search_path', '', false);" in dump_end
    assert dump_end.rstrip().endswith("SET search_path = public, pg_catalog;")
    assert "CREATE TABLE pinned_report_layout" in historical_migrations


def test_data_plane_creates_an_entra_only_budget_ledger() -> None:
    assert "resource ledgerStorage 'Microsoft.Storage/storageAccounts@" in DATA_PLANE
    assert (
        "resource ledgerTable 'Microsoft.Storage/storageAccounts/tableServices/tables@"
        in DATA_PLANE
    )
    assert "allowSharedKeyAccess: false" in DATA_PLANE
    assert "publicNetworkAccess: 'Enabled'" in DATA_PLANE
    assert "bypass: 'AzureServices'" in DATA_PLANE
    assert "name: ledgerTableName" in DATA_PLANE
    assert (
        "var ledgerTableEndpoint = 'https://${ledgerStorage.name}.table."
        "${environment().suffixes.storage}'" in DATA_PLANE
    )
    assert "output ledgerTableEndpoint string = ledgerTableEndpoint" in DATA_PLANE


def test_ledger_has_its_own_table_private_endpoint_without_opening_the_firewall() -> None:
    ledger = DATA_PLANE.split("resource ledgerStorage ", 1)[1].split(
        "resource ledgerTableService ", 1
    )[0]
    assert "defaultAction: 'Deny'" in ledger
    assert "ipRules: []" in ledger
    assert "allowSharedKeyAccess: false" in ledger
    endpoint = DATA_PLANE.split("resource ledgerTablePrivateEndpoint ", 1)[1].split(
        "resource ledgerTablePrivateDnsZoneGroup ", 1
    )[0]
    assert "name: 'pe-${ledgerStorageName}-table'" in endpoint
    assert "privateLinkServiceId: ledgerStorage.id" in endpoint
    assert "id: privateEndpointSubnet.id" in endpoint
    assert "'table'" in endpoint
    dns = DATA_PLANE.split("resource ledgerTablePrivateDnsZoneGroup ", 1)[1].split(
        "module keyVaultPrivateEndpoint ", 1
    )[0]
    assert "parent: ledgerTablePrivateEndpoint" in dns
    assert "privateDnsZoneId: tablePrivateDnsZone.id" in dns


def test_ledger_and_telemetry_roles_are_deterministic_and_scoped() -> None:
    assert "resource telemetryLedgerContributor" in DATA_PLANE
    assert "resource apimLedgerContributor" in DATA_PLANE
    assert "scope: ledgerTable" in DATA_PLANE
    assert "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3" in DATA_PLANE
    assert "name: guid(workspace.id, functionApp.id, 'log-analytics-reader')" in DATA_PLANE


def test_api_projects_model_access_using_its_exact_ledger_and_identity() -> None:
    api = DATA_PLANE.split("resource api 'Microsoft.Web/sites", 1)[1].split(
        "resource functionApp ", 1
    )[0]
    for setting in (
        "{ name: 'LEDGER_SYNC_ENABLED', value: 'true' }",
        "{ name: 'LEDGER_TABLE_ENDPOINT', value: ledgerTableEndpoint }",
        "{ name: 'LEDGER_TABLE_NAME', value: ledgerTableName }",
    ):
        assert api.count(setting) == 1
    role = DATA_PLANE.split("resource apiLedgerContributor ", 1)[1].split(
        "resource telemetryLedgerContributor ", 1
    )[0]
    assert "name: guid(ledgerTable.id, api.id, 'table-data-contributor')" in role
    assert "scope: ledgerTable" in role
    assert "principalId: api.identity.principalId" in role
    assert "roleDefinitionId: tableDataContributorRoleDefinitionId" in role
    assert "scope: ledgerStorage" not in role


def test_existing_api_model_access_upgrade_reuses_ledger_and_preserves_settings() -> None:
    upgrade = (ROOT / "infra/model-access-upgrade.bicep").read_text(encoding="utf-8")
    roles = (ROOT / "infra/modules/model-access-ledger-rbac.bicep").read_text(encoding="utf-8")
    assert "targetScope = 'resourceGroup'" in upgrade
    assert "param apiNames string[]" in upgrade
    assert "for (apiName, index) in apiNames" in upgrade
    assert "scope: resourceGroup(ledgerResourceGroupName)" in upgrade
    assert "apiPrincipalId: apis[index].identity.principalId" in upgrade
    assert "apiResourceId: apis[index].id" in upgrade
    assert "@secure()\nparam currentApiSettings object" in upgrade
    assert "union(currentApiSettings[apiName], {" in upgrade
    assert "list(" not in upgrade
    assert "LEDGER_SYNC_ENABLED: 'true'" in upgrade
    assert "LEDGER_TABLE_ENDPOINT: ledgerStorage.properties.primaryEndpoints.table" in upgrade
    assert "LEDGER_TABLE_NAME: ledgerTableName" in upgrade
    assert "dependsOn: [\n    ledgerAccess[index]" in upgrade
    assert roles.count(" existing = {") == 3
    assert "guid(ledgerTable.id, apiResourceId, 'table-data-contributor')" in roles
    assert "scope: ledgerTable" in roles and "scope: ledgerStorage" not in roles
    assert "principalId: apiPrincipalId" in roles
    assert "'0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'" in roles
    assert "Microsoft.Network/" not in upgrade + roles
    assert "listKeys(" not in upgrade + roles
    assert "output " not in upgrade + roles


def test_api_ledger_private_network_is_wired_for_new_and_existing_installations() -> None:
    upgrade = (ROOT / "infra/model-access-network-upgrade.bicep").read_text(encoding="utf-8")
    for template in (DATA_PLANE, upgrade):
        subnet = template.split("resource apiSubnet ", 1)[1].split("\nresource ", 1)[0]
        assert "parent: virtualNetwork" in subnet
        if template == upgrade:
            assert "serviceName: 'Microsoft.Web/serverFarms'" in subnet
        integration = template.split("resource apiVnetIntegration ", 1)[1].split(
            "\nresource ", 1,
        )[0]
        assert "parent: api" in integration
        assert "name: 'virtualNetwork'" in integration
        assert "subnetResourceId: apiSubnet.id" in integration
        assert "swiftSupported: true" in integration
    assert "addressPrefix: '10.42.3.64/27'" in NETWORK
    assert "serviceName: 'Microsoft.Web/serverFarms'" in NETWORK
    assert "Microsoft.Storage/" not in upgrade
    assert "Microsoft.Authorization/" not in upgrade
    assert "appsettings" not in upgrade
    assert "param apiSubnetAddressPrefix string = '10.42.3.64/27'" in upgrade


def test_databricks_oauth_is_opt_in_for_api_publisher_and_scoped_permissions() -> None:
    for template in (MAIN, DATA_PLANE, CONTROL_PLANE, CONTROL_PLANE_APIM_RBAC):
        assert "param databricksOAuthEnabled bool = false" in template
    assert "databricksOAuthEnabled: provisionControlPlane && databricksOAuthEnabled" in MAIN
    assert MAIN.count("databricksOAuthEnabled: databricksOAuthEnabled") == 2
    for template in (DATA_PLANE, CONTROL_PLANE):
        assert (
            "{ name: 'DATABRICKS_OAUTH_ENABLED', value: string(databricksOAuthEnabled) }"
            in template
        )
    oauth = CONTROL_PLANE_APIM_RBAC.split("var oauthActions = ", 1)[1].split(
        "resource apim ", 1
    )[0]
    assert oauth.startswith("databricksOAuthEnabled ? [")
    assert "] : []" in oauth
    assert "*" not in oauth and "/delete'" not in oauth
    for suffix in ("", "/authorizations", "/authorizations/accessPolicies"):
        for operation in ("read", "write"):
            action = f"Microsoft.ApiManagement/service/authorizationProviders{suffix}/{operation}"
            assert action in oauth
    assert "], oauthActions, userGatewayActions, jwtOnlyActions)" in CONTROL_PLANE_APIM_RBAC
    assert (
        "Microsoft.ApiManagement/service/apis/operations/write"
        not in CONTROL_PLANE_APIM_BASE_ACTIONS
    )


def test_jwt_only_ingress_operation_creation_is_an_explicit_publisher_permission() -> None:
    for template in (MAIN, CONTROL_PLANE_APIM_RBAC):
        assert "param userGatewayJwtOnlyEnabled bool = false" in template
    actions = CONTROL_PLANE_APIM_RBAC.split(
        "var jwtOnlyActions = userGatewayJwtOnlyEnabled ? [", 1,
    )[1].split("] : []", 1)[0]
    assert actions.strip() == "'Microsoft.ApiManagement/service/apis/operations/write'"
    assert "userGatewayJwtOnlyEnabled: userGatewayJwtOnlyEnabled" in MAIN
    assert "], oauthActions, userGatewayActions, jwtOnlyActions)" in CONTROL_PLANE_APIM_RBAC
    assert (
        "Microsoft.ApiManagement/service/apis/operations/write"
        not in CONTROL_PLANE_APIM_BASE_ACTIONS
    )


def test_control_plane_features_default_to_disabled() -> None:
    for declaration in (
        "param provisionControlPlane bool = false",
        "param controlPlaneEnabled bool = false",
        "param gatewayReleaseWorkerEnabled bool = false",
        "param gatewayApplicationKeyManagementEnabled bool = false",
    ):
        assert declaration in MAIN
    assert "effectivePublicationWorkerEnabled = publicationWorkerEnabled" in CONTROL_PLANE
    assert "effectiveReleaseWorkerEnabled = releaseWorkerEnabled" in CONTROL_PLANE


def test_standard_image_generation_does_not_restore_the_retired_opt_in() -> None:
    for template in (MAIN, DATA_PLANE, CONTROL_PLANE):
        assert "imageGenerationEnabled" not in template
        assert "IMAGE_GENERATION_ENABLED" not in template


def test_application_creation_is_gated_and_uses_the_exact_platform_ledger() -> None:
    assert "param gatewayApplicationProvisioningEnabled bool = false" in MAIN
    assert (
        "gatewayApplicationProvisioningEnabled: provisionControlPlane "
        "&& gatewayApplicationProvisioningEnabled" in MAIN
    )
    assert "ledgerStorageName: dataPlane.outputs.ledgerStorageName" in MAIN
    assert "ledgerTableEndpoint: dataPlane.outputs.ledgerTableEndpoint" in MAIN
    assert MAIN.count("apimProductId: apimProductId") == 2
    assert "value: string(applicationProvisioningEnabled)" in CONTROL_PLANE
    release = (ROOT / "infra/runtime-release.bicep").read_text(encoding="utf-8")
    assert "union(currentApiSettings" in release
    assert "union(currentControlPlaneSettings" in release
    assert release.count("GATEWAY_RELEASE_WORKER_ENABLED: string(releaseWorkerEnabled)") == 2
    assert release.count("APIM_USAGE_OBSERVER_URL: usageObserverUrl") == 2
    assert release.count("APIM_USAGE_OBSERVER_KEY_NAMED_VALUE: usageObserverKeyNamedValue") == 2
    assert "resource applicationProduct " in APIM_INTEGRATION
    assert "name: 'turnstile-ai-consumers'" in APIM_INTEGRATION
    for parameter, setting in (
        ("apimTargetRegistryEnabled", "APIM_TARGET_REGISTRY_ENABLED"),
        ("selfHostedGatewayEnabled", "SELF_HOSTED_GATEWAY_ENABLED"),
        ("selfHostedGatewayProvisioningEnabled", "SELF_HOSTED_GATEWAY_PROVISIONING_ENABLED"),
        ("multiApimTargetRolloutEnabled", "MULTI_APIM_TARGET_ROLLOUT_ENABLED"),
    ):
        assert f"param {parameter} bool = true" in release
        assert release.count(f"{setting}: string({parameter})") == 2
    role = CONTROL_PLANE.split("resource applicationLedgerContributor", 1)[1].split(
        "resource functionDatabaseSecretReader", 1
    )[0]
    assert "if (applicationProvisioningEnabled)" not in role
    assert "scope: ledgerTable" in role
    assert "principalId: functionApp.identity.principalId" in role
    assert "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3" in role
    for template in (DATA_PLANE, CONTROL_PLANE):
        for setting in (
            "APIM_PRODUCT_ID", "LEDGER_TABLE_ENDPOINT", "LEDGER_TABLE_NAME",
            "GATEWAY_APPLICATION_PROVISIONING_ENABLED",
            "GATEWAY_APPLICATION_DEFAULT_MONTHLY_TOKEN_LIMIT",
            "GATEWAY_APPLICATION_DEFAULT_TOKENS_PER_MINUTE",
        ):
            assert f"name: '{setting}'" in template
    for action in (
        "Microsoft.Authorization/permissions/read",
        "Microsoft.ApiManagement/service/subscriptions/read",
        "Microsoft.ApiManagement/service/subscriptions/write",
        "Microsoft.ApiManagement/service/products/apis/read",
        "Microsoft.ApiManagement/service/apis/policies/read",
        "Microsoft.ApiManagement/service/gateways/read",
    ):
        assert action in CONTROL_PLANE_APIM_RBAC
    assert "listSecrets" not in CONTROL_PLANE_APIM_RBAC
    assert "param userGatewayRetirementEnabled bool = false" in CONTROL_PLANE_APIM_RBAC
    retirement = CONTROL_PLANE_APIM_RBAC.split(
        "var userGatewayActions = userGatewayRetirementEnabled ? [", 1,
    )[1].split("] : []", 1)[0]
    assert retirement.strip() == "'Microsoft.ApiManagement/service/subscriptions/delete'"
    assert "], oauthActions, userGatewayActions, jwtOnlyActions)" in CONTROL_PLANE_APIM_RBAC
    assert "userGatewayRetirementEnabled: directoryEmptyInitializationAllowed" in MAIN


def test_control_plane_initialization_roles_do_not_depend_on_worker_activation() -> None:
    for name in (
        "routeContributor", "routeCredentialWriter", "applicationLedgerContributor",
        "onboardingLedgerRoleDelegator", "onboardingRouteRoleDelegator",
        "onboardingCredentialVaultRoleDelegator",
    ):
        declaration = CONTROL_PLANE.split(f"resource {name} ", 1)[1].splitlines()[0]
        assert " = {" in declaration
        assert "if (" not in declaration
    event_hub = CONTROL_PLANE.split("resource onboardingEventHubRoleDelegator ", 1)[1]
    assert "if (!empty(eventHubNamespaceName))" in event_hub.splitlines()[0]
    assert "var effectiveEnabled =" in CONTROL_PLANE
    assert "value: string(effectiveEnabled)" in CONTROL_PLANE
    assert (
        "module controlPlane 'modules/control-plane-function.bicep' = if (provisionControlPlane)"
        in MAIN
    )


def test_observer_stage_prepares_publisher_key_access_after_named_value_creation() -> None:
    observer = (ROOT / "infra/envoy-cache-adapter/main.bicep").read_text(encoding="utf-8")
    access = observer.split("module publisherObserverKeyAccess ", 1)[1].split("output ", 1)[0]
    assert "if (!empty(publisherPrincipalId))" in access
    assert "apimIntegration.outputs.namedValueName" in access
    assert "publisherPrincipalId: publisherPrincipalId" in access
    assert "output controlPlanePrincipalId string = provisionControlPlane ?" in MAIN


def test_control_plane_uses_its_own_flex_plan_and_the_platform_vnet() -> None:
    assert "appServicePlanName:" not in MAIN.split("module controlPlane", 1)[1].split(
        "module controlPlaneApimRbac", 1
    )[0]
    assert "resourcePrefix: resourcePrefix" in MAIN
    assert "virtualNetworkName: 'vnet-${resourcePrefix}-${suffix}'" in MAIN
    assert "apimGatewayUrl: effectiveGatewayApiPath" in MAIN
    assert "var storageName = 'stturnstilecp${take(suffix, 11)}'" in CONTROL_PLANE
    assert "var functionName = 'func-${resourcePrefix}-control-${suffix}'" in CONTROL_PLANE
    assert "var planName = 'plan-${resourcePrefix}-control-${suffix}'" in CONTROL_PLANE
    assert "plan-finops" not in CONTROL_PLANE
    assert "vnet-finops" not in CONTROL_PLANE


def test_foundry_managed_identity_access_matches_account_role_contract() -> None:
    from turnstile_core.domain.runtime_models import FOUNDRY_INFERENCE_ROLE_ID

    role = (ROOT / "infra/modules/foundry-managed-identity-rbac.bicep").read_text()
    entry = (ROOT / "infra/foundry-managed-identity-access.bicep").read_text()
    assert FOUNDRY_INFERENCE_ROLE_ID in role
    assert "accounts@2025-06-01' existing" in role
    assert "scope: account" in role
    assert "name: guid(account.id, apimPrincipalId, inferenceRoleId)" in role
    assert "principalId: apimPrincipalId" in role
    assert "principalType: 'ServicePrincipal'" in role
    assert "roleDefinitionId: inferenceRoleId" in role
    assert "includes account key access" in role
    assert "targetScope = 'subscription'" in entry
    assert "'modules/foundry-managed-identity-rbac.bicep'" in entry
    assert "publicNetworkAccess" not in role + entry
    assert "foundry-managed-identity" not in MAIN
    documentation = (ROOT / "docs/deployment.md").read_text()
    assert "foundry-managed-identity-access.bicep" in documentation
    assert FOUNDRY_INFERENCE_ROLE_ID in documentation
    assert "Cognitive Services OpenAI User" in documentation
    assert "does not read or output keys" in documentation


def test_application_key_management_role_is_least_privilege() -> None:
    actions = {
        line.strip().strip("'")
        for line in APPLICATION_KEY_MANAGEMENT_RBAC.split("actions: [", 1)[1]
        .split("]", 1)[0]
        .splitlines()
        if line.strip().startswith("'")
    }
    assert actions == {
        "Microsoft.ApiManagement/service/subscriptions/read",
        "Microsoft.ApiManagement/service/subscriptions/listSecrets/action",
        "Microsoft.ApiManagement/service/subscriptions/regeneratePrimaryKey/action",
        "Microsoft.ApiManagement/service/subscriptions/regenerateSecondaryKey/action",
    }
    assert "scope: apim" in APPLICATION_KEY_MANAGEMENT_RBAC


def test_apim_inventory_role_is_read_only_and_resource_scoped() -> None:
    inventory_role = APPLICATION_KEY_MANAGEMENT_RBAC.split("resource inventoryReaderRole ", 1)[1]
    actions = {
        line.strip().strip("'")
        for line in inventory_role.split("actions: [", 1)[1].split("]", 1)[0].splitlines()
        if line.strip().startswith("'")
    }
    assert actions == {
        "Microsoft.Authorization/permissions/read",
        "Microsoft.ApiManagement/service/read",
        "Microsoft.ApiManagement/service/apis/read",
        "Microsoft.ApiManagement/service/apis/operations/read",
        "Microsoft.ApiManagement/service/apis/policies/read",
        "Microsoft.ApiManagement/service/apis/operations/policies/read",
        "Microsoft.ApiManagement/service/gateways/read",
        "Microsoft.ApiManagement/service/gateways/apis/read",
        "Microsoft.ApiManagement/service/gateways/hostnameConfigurations/read",
        "Microsoft.ApiManagement/service/gateways/certificateAuthorities/read",
    }
    assignment = inventory_role.split("resource apiInventoryReaders ", 1)[1]
    assert "scope: apim" in assignment
    assert "principalId: apiPrincipalId" in assignment
    assert "roleDefinitionId: inventoryReaderRole.id" in assignment
    assert "dataActions: []" in inventory_role


def test_control_plane_role_has_no_subscription_or_resource_group_scope() -> None:
    assert "scope: apim" in CONTROL_PLANE_APIM_RBAC
    assert "assignableScopes: [" in CONTROL_PLANE_APIM_RBAC
    assert "resourceGroup().id" in CONTROL_PLANE_APIM_RBAC


def test_publisher_observer_key_read_is_scoped_to_one_named_value() -> None:
    source = (ROOT / "infra/modules/observer-named-value-rbac.bicep").read_text(
        encoding="utf-8"
    )
    assert "param apimName string" in source
    assert "param observerKeyNamedValue string" in source
    assert "param publisherPrincipalId string" in source
    assert "parent: apim" in source
    assert "name: observerKeyNamedValue" in source
    actions = source.split("actions: [", 1)[1].split("]", 1)[0]
    assert actions.strip() == "'Microsoft.ApiManagement/service/namedValues/listValue/action'"
    assert "scope: observerKey" in source
    assert "scope: apim" not in source
    assert "principalId: publisherPrincipalId" in source
    assert "principalType: 'ServicePrincipal'" in source
    assert "dataActions: []" in source
    assert "module publisherObserverKeyAccess 'modules/observer-named-value-rbac.bicep'" in MAIN
    assert "if (provisionControlPlane && !empty(apimUsageObserver.keyNamedValue))" in MAIN
    assert "observerKeyNamedValue: apimUsageObserver.keyNamedValue" in MAIN
    assert "publisherPrincipalId: controlPlane!.outputs.principalId" in MAIN
    assert all(value not in source for value in ("xle-", "finops-", "75038ef6", "*/"))


def test_custom_roles_use_installation_specific_names() -> None:
    for template in (CONTROL_PLANE_APIM_RBAC, APPLICATION_KEY_MANAGEMENT_RBAC):
        assert "var roleNameSuffix = uniqueString(resourceGroup().id)" in template
        assert "${roleNameSuffix}'" in template
    assert "roleName: 'Turnstile APIM Publisher ${roleNameSuffix}'" in CONTROL_PLANE_APIM_RBAC
    assert (
        "roleName: 'Turnstile APIM Subscription Key Operator ${roleNameSuffix}'"
        in APPLICATION_KEY_MANAGEMENT_RBAC
    )
    assert "roleName: 'FinOps" not in CONTROL_PLANE_APIM_RBAC
    assert "roleName: 'FinOps" not in APPLICATION_KEY_MANAGEMENT_RBAC


def test_example_parameters_are_non_secret_and_environment_neutral() -> None:
    assert PARAMETERS["resourcePrefix"]["value"] == "turnstile"
    assert PARAMETERS["entraClientId"]["value"] == ""
    assert PARAMETERS["entraAllowedEmailDomains"]["value"] == []
    for secret in (
        "postgresAdministratorPassword",
        "credentialEncryptionKey",
        "managementApiKey",
        "apimSubscriptionKey",
        "apimProbeSubscriptionKey",
    ):
        assert secret not in PARAMETERS
    serialized = json.dumps(PARAMETERS)
    for forbidden in ("xle-", "sebpvmm", "2b04b108", "azurewebsites.net"):
        assert forbidden not in serialized


def test_management_shared_secret_is_not_provisioned() -> None:
    for source in (MAIN, DATA_PLANE):
        assert "managementApiKey" not in source
        assert "MANAGEMENT_API_KEY" not in source
        assert "management-api-key" not in source
    assert "CREDENTIAL_ENCRYPTION_KEY" in DATA_PLANE
    assert "apim-subscription-key" in DATA_PLANE
    assert "apim-probe-subscription-key" in DATA_PLANE


def test_platform_identities_can_delegate_scoped_apim_dependency_roles() -> None:
    expected_roles = (
        ("usageEventHub", "2b629674-e913-4c01-ae53-ef4638d8f975"),
        ("ledgerTable", "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3"),
        ("routeTable", "76199698-9eea-4c19-bc75-cec21354c6b6"),
        ("credentialVault", "4633458b-17de-408a-b874-0445c86b69e6"),
    )
    for template in (DATA_PLANE, CONTROL_PLANE):
        assert "f58310d9-a9f6-439a-9e8d-f62e7b41a168" in template
        assert "312a565d-c81f-4fd8-895a-4e21e48d571c" in template
        assert "conditionVersion: '2.0'" in template
        for scope_name, role_id in expected_roles:
            assert f"scope: {scope_name}" in template
            assert f"GuidEquals {{{role_id}}}" in template
    assert "312a565d-c81f-4fd8-895a-4e21e48d571c" in MAIN
    assert "eventHubNamespaceName: dataPlane.outputs.eventHubNamespaceName" in MAIN
    assert "eventHubName: dataPlane.outputs.eventHubName" in MAIN


def test_runtime_diagnostic_access_is_generic_probe_scoped_and_not_key_management() -> None:
    from turnstile_core.domain.runtime_models import RuntimeDiagnosticAccess

    template_rel_path = RuntimeDiagnosticAccess.model_fields["template_path"].default
    assert template_rel_path == "infra/modules/runtime-diagnostic-rbac.bicep"
    source = (ROOT / template_rel_path).read_text(encoding="utf-8")
    integration = (ROOT / "infra/modules/apim-integration.bicep").read_text(encoding="utf-8")
    contract = json.loads(
        (ROOT / "turnstile_core/domain/apim_publication_permissions.json").read_text(
            encoding="utf-8"
        )
    )
    assert "output probeSubscriptionId string = probeSubscription.name" in integration
    assert (
        "loadJsonContent('../../turnstile_core/domain/apim_publication_permissions.json').probe"
        in source
    )
    assert "actions: probePermissions" in source
    assert set(contract["probe"]) == {
        "Microsoft.Authorization/permissions/read",
        "Microsoft.ApiManagement/service/subscriptions/read",
        "Microsoft.ApiManagement/service/subscriptions/listSecrets/action",
    }
    assert "param apimName string\n" in source
    assert "param probeSubscriptionId string\n" in source
    assert "param apiPrincipalIds string[]" in source
    assert "scope: probe" in source
    assert "scope: apim" not in source
    assert "principalType: 'ServicePrincipal'" in source
    assert "union(apiPrincipalIds, [])" in source
    assert "guid(probe.id, principalId, diagnosticReader.id)" in source
    assert "resourceGroup().id" in source
    assert "existing = {" in source
    assert all(value not in source for value in ("xle-", "contoso", "regenerate", "Contributor"))
    assert "module publisherProbeAccess 'runtime-diagnostic-rbac.bicep'" in CONTROL_PLANE_APIM_RBAC
    assert "module runtimeDiagnosticRbac 'modules/runtime-diagnostic-rbac.bicep'" in MAIN
    diagnostic = MAIN.split("module runtimeDiagnosticRbac", 1)[1].split("\nvar ", 1)[0]
    assert "probeSubscriptionId: apimProbeSubscriptionId" in diagnostic
    assert "apimIntegration.outputs" not in diagnostic
    assert "dependsOn: [\n    apimIntegration\n  ]" in diagnostic
    assert "output runtimeDiagnosticScope string = runtimeDiagnosticRbac.outputs.probeScope" in MAIN
    assert (
        "output publisherProbeScope string = provisionControlPlane ? runtimeDiagnosticRbac"
        in MAIN
    )

