targetScope = 'subscription'

type DisabledUsageObserver = {
  mode: 'disabled'
  url: ''
  keyNamedValue: ''
  legacyFoundryUpstreamHost: ''
  legacyFoundryUpstreamBasePath: ''
  legacyDatabricksUpstreamHost: ''
  legacyDatabricksUpstreamBasePath: ''
}

type EnabledUsageObserver = {
  mode: 'enabled'
  @minLength(1)
  url: string
  @minLength(1)
  keyNamedValue: string
  @minLength(1)
  legacyFoundryUpstreamHost: string
  @minLength(1)
  legacyFoundryUpstreamBasePath: string
  @minLength(1)
  legacyDatabricksUpstreamHost: string
  @minLength(1)
  legacyDatabricksUpstreamBasePath: string
}

@description('Short lowercase prefix used in globally unique resource names.')
@minLength(3)
@maxLength(12)
param resourcePrefix string = 'turnstile'

@description('Resource group created for the Turnstile platform.')
param resourceGroupName string = '${resourcePrefix}-platform'

param location string
param postgresLocation string = location

@description('APIM publisher contact shown by Azure.')
param apimPublisherEmail string

@description('APIM publisher display name.')
param apimPublisherName string = 'Turnstile'

@description('StandardV2 reaches the private ledger through outbound virtual network integration; Developer is injected into the platform virtual network in External mode.')
@allowed([
  'Developer'
  'StandardV2'
])
param apimSkuName string = 'StandardV2'

@minValue(1)
param apimCapacity int = 1

@description('Create the APIM service. Set false only when adopting the deterministic APIM service in an existing Turnstile environment.')
param provisionApimService bool = true

@description('Create the PostgreSQL server, database, and Azure-services firewall rule. Set false only when adopting the deterministic database in an existing Turnstile environment.')
param provisionPostgres bool = true

@description('Deploy the bootstrap API, operations, and policies. Disable after the first model publication so infrastructure reruns cannot overwrite a live gateway revision.')
param deployApimBootstrap bool = true

@description('Name of an existing APIM service when provisionApimService is false.')
param existingApimName string = ''

@description('Resource group of an existing APIM service when provisionApimService is false.')
param existingApimResourceGroupName string = ''

@description('Principal ID of an existing APIM system-assigned identity when provisionApimService is false.')
param existingApimPrincipalId string = ''

@description('Gateway origin of an existing APIM service when provisionApimService is false.')
param existingApimGatewayUrl string = ''

@description('Environment-unique API identifier within the APIM service.')
param apimApiId string = 'turnstile-llm'

@description('Environment-unique API path within the APIM gateway.')
param gatewayApiRelativePath string = 'turnstile/llm'

@description('Environment-unique APIM product identifier.')
param apimProductId string = 'finops-ai-consumers'

@description('Environment-unique dashboard subscription identifier.')
param apimDashboardSubscriptionId string = 'turnstile-dashboard'

@description('Environment-unique publisher probe subscription identifier.')
param apimProbeSubscriptionId string = 'turnstile-publisher-probe'

@description('Environment-unique Application Insights logger identifier.')
param apimAppInsightsLoggerId string = 'finops-appinsights'

@description('Environment-unique Event Hub logger identifier.')
param apimEventHubLoggerId string = 'finops-token-usage-eventhub'

@description('Environment-unique APIM diagnostic setting name.')
param apimDiagnosticSettingName string = 'finops-llm-token-logs'

@description('Environment-unique Observer adapter key named value.')
param observerAdapterKeyNamedValueName string = 'turnstile-envoy-adapter-key'

@secure()
@minLength(16)
param postgresAdministratorPassword string

@secure()
param credentialEncryptionKey string

@secure()
param apimSubscriptionKey string

@secure()
param apimProbeSubscriptionKey string

@minValue(1)
param apimTokensPerMinute int = 100000

@description('Optional onboarded model alias used by publication probes. Leave empty on first deployment.')
param apimRegressionModelKey string = ''

@description('Temporary upgrade bridge for an existing gateway whose legacy Foundry/Databricks models have not yet been adopted into dynamic publication bindings. Fresh deployments must leave this false.')
param preserveLegacyProviderRouting bool = false

@description('Entra tenant that issues employee tokens for interactive clients such as Claude Desktop.')
param employeeTenantId string = subscription().tenantId

@description('Public client application ID used by employee desktop clients.')
param employeeClientId string = entraClientId

@description('Application ID of the model API that employee tokens are issued for.')
param employeeAudience string = entraClientId

@description('Per-minute burst ceiling for each validated employee. The monthly allowance is enforced from the Table Storage ledger, not from an APIM counter.')
@minValue(1)
param employeeTokensPerMinute int = 100000

@description('Budget ledger table name.')
param ledgerTableName string = 'TurnstileLedger'

@description('Organization ID attributed to employee desktop traffic. Must equal the enterprise catalog organization id, or employee usage rolls up to an organization that does not exist and the parent total comes out smaller than its own department.')
param employeeOrgId string = 'organization-default'

@description('Organization name attributed to employee desktop traffic. Must match the catalog organization name for the same reason.')
param employeeOrgName string = 'Default Organization'

@description('Maps FinOps department IDs, emitted as Entra app roles, to their display names.')
param employeeDepartmentMap object = {}

@description('Maps Entra client application IDs to the Agent name attributed to their traffic.')
param employeeClientMap object = {}

@description('Refines the Agent name from the User-Agent, most specific entry first. Every token must be present for an entry to match; no match keeps the client-map name.')
param employeeSurfaceMap array = []

@description('Maps trusted APIM subscription IDs to Agent identities for subscription-key callers.')
param subscriptionAgentMap object = {}

@description('Public client ID of the Microsoft Entra SPA used by the Turnstile web app.')
param entraClientId string = ''

@description('Exact email domains allowed to sign in through Microsoft Entra.')
param entraAllowedEmailDomains array = []

@description('Email address for the first password Owner created only when the user table is empty.')
param bootstrapOwnerEmail string

@description('Locally generated scrypt hash for the first Owner password. Plaintext is never deployed.')
@secure()
param bootstrapOwnerPasswordHash string

@description('Explicit opt-in for a new, empty business database only. Existing installations use the directory upgrade CLI.')
param directoryEmptyInitializationAllowed bool = false

@description('Matching core runtime SHA-256; the deploy runner supplies it for explicit empty-directory installations.')
param directoryExpectedCoreDigest string = ''

@description('Provision the isolated APIM publication Function with publishing disabled until explicitly enabled.')
param provisionControlPlane bool = false

@description('Allow the isolated control-plane Function to process queued gateway publications.')
param controlPlaneEnabled bool = false

@description('Allow the isolated control-plane Function to process queued Gateway Release operations.')
param gatewayReleaseWorkerEnabled bool = false

@description('Allow Owners to reveal and rotate governed APIM subscription keys through the Turnstile API.')
param gatewayApplicationKeyManagementEnabled bool = false

@description('Allow governed Application creation after ledger and APIM dependencies are ready.')
param gatewayApplicationProvisioningEnabled bool = false

@description('Enable Databricks OAuth M2M connection support and its scoped Publisher permissions.')
param databricksOAuthEnabled bool = false

@minValue(1)
param gatewayApplicationDefaultMonthlyTokenLimit int = 100000

@minValue(1)
param gatewayApplicationDefaultTokensPerMinute int = 100000

@description('All-or-nothing transparent usage observer configuration.')
@discriminator('mode')
param apimUsageObserver DisabledUsageObserver | EnabledUsageObserver = {
  mode: 'disabled'
  url: ''
  keyNamedValue: ''
  legacyFoundryUpstreamHost: ''
  legacyFoundryUpstreamBasePath: ''
  legacyDatabricksUpstreamHost: ''
  legacyDatabricksUpstreamBasePath: ''
}

@description('Activate historical fallback observer routes only after route reconciliation is active.')
param apimUsageObserverLegacyRoutingEnabled bool = false

param postgresAdministratorLogin string = 'turnstileadmin'
param postgresSkuName string = 'Standard_B1ms'
param postgresTier string = 'Burstable'
param suffix string = uniqueString(subscription().id, resourceGroupName)

resource platformResourceGroup 'Microsoft.Resources/resourceGroups@2024-11-01' = {
  name: resourceGroupName
  location: location
  tags: {
    workload: 'turnstile'
    dataClassification: 'usage-metadata-only'
  }
}

var effectiveApimResourceGroupName = provisionApimService ? platformResourceGroup.name : existingApimResourceGroupName
var provisionApimOutboundNetwork = provisionApimService

module platformNetwork 'modules/platform-network.bicep' = if (provisionApimService) {
  name: 'turnstile-platform-network'
  scope: platformResourceGroup
  params: {
    location: location
    virtualNetworkName: 'vnet-${resourcePrefix}-${suffix}'
    apimSkuName: apimSkuName
    apimNetworkSecurityGroupName: 'nsg-${resourcePrefix}-apim-${suffix}'
  }
}

module apim 'modules/apim-service.bicep' = if (provisionApimService) {
  name: 'turnstile-apim'
  scope: platformResourceGroup
  params: {
    name: 'apim-${resourcePrefix}-${suffix}'
    location: location
    publisherEmail: apimPublisherEmail
    publisherName: apimPublisherName
    skuName: apimSkuName
    capacity: apimCapacity
    outboundSubnetResourceId: platformNetwork!.outputs.apimSubnetId
  }
}

var effectiveApimName = provisionApimService ? apim!.outputs.name : existingApimName
var effectiveApimPrincipalId = provisionApimService ? apim!.outputs.principalId : existingApimPrincipalId
var effectiveApimGatewayUrl = provisionApimService ? apim!.outputs.gatewayUrl : existingApimGatewayUrl
var effectiveGatewayApiPath = '${effectiveApimGatewayUrl}/${gatewayApiRelativePath}'

module dataPlane 'modules/data-plane.bicep' = {
  name: 'turnstile-data-plane'
  scope: platformResourceGroup
  params: {
    location: location
    provisionApimOutboundNetwork: provisionApimOutboundNetwork
    apimSkuName: apimSkuName
    postgresLocation: postgresLocation
    resourcePrefix: resourcePrefix
    suffix: suffix
    postgresAdministratorLogin: postgresAdministratorLogin
    postgresAdministratorPassword: postgresAdministratorPassword
    postgresSkuName: postgresSkuName
    postgresTier: postgresTier
    provisionPostgres: provisionPostgres
    credentialEncryptionKey: credentialEncryptionKey
    apimSubscriptionKey: apimSubscriptionKey
    apimProbeSubscriptionKey: apimProbeSubscriptionKey
    apimPrincipalId: effectiveApimPrincipalId
    apimResourceGroupName: effectiveApimResourceGroupName
    apimName: effectiveApimName
    apimApiId: apimApiId
    apimProductId: apimProductId
    apimGatewayUrl: effectiveGatewayApiPath
    ledgerTableName: ledgerTableName
    gatewayReleaseWorkerEnabled: provisionControlPlane && gatewayReleaseWorkerEnabled && apimUsageObserver.mode == 'enabled'
    gatewayApplicationKeyManagementEnabled: gatewayApplicationKeyManagementEnabled
    gatewayApplicationProvisioningEnabled: provisionControlPlane && gatewayApplicationProvisioningEnabled
    databricksOAuthEnabled: provisionControlPlane && databricksOAuthEnabled
    gatewayApplicationDefaultMonthlyTokenLimit: gatewayApplicationDefaultMonthlyTokenLimit
    gatewayApplicationDefaultTokensPerMinute: gatewayApplicationDefaultTokensPerMinute
    entraClientId: entraClientId
    entraAllowedEmailDomains: entraAllowedEmailDomains
    bootstrapOwnerEmail: bootstrapOwnerEmail
    bootstrapOwnerPasswordHash: bootstrapOwnerPasswordHash
    directoryEmptyInitializationAllowed: directoryEmptyInitializationAllowed
    directoryExpectedCoreDigest: directoryExpectedCoreDigest
  }
}

module apimOutboundNetwork 'modules/apim-service.bicep' = if (provisionApimOutboundNetwork) {
  name: 'turnstile-apim-outbound-network'
  scope: platformResourceGroup
  params: {
    name: effectiveApimName
    location: location
    publisherEmail: apimPublisherEmail
    publisherName: apimPublisherName
    skuName: apimSkuName
    capacity: apimCapacity
    outboundSubnetResourceId: dataPlane.outputs.apimOutboundSubnetId
  }
}

module apimIntegration 'modules/apim-integration.bicep' = if (deployApimBootstrap) {
  name: 'turnstile-apim-integration-${take(suffix, 13)}'
  scope: resourceGroup(effectiveApimResourceGroupName)
  dependsOn: [
    apimOutboundNetwork
  ]
  params: {
    apimName: effectiveApimName
    apiId: apimApiId
    apiPath: gatewayApiRelativePath
    productId: apimProductId
    dashboardSubscriptionId: apimDashboardSubscriptionId
    probeSubscriptionId: apimProbeSubscriptionId
    appInsightsLoggerId: apimAppInsightsLoggerId
    eventHubLoggerId: apimEventHubLoggerId
    diagnosticSettingName: apimDiagnosticSettingName
    eventHubNamespaceResourceId: dataPlane.outputs.eventHubNamespaceResourceId
    eventHubNamespaceName: dataPlane.outputs.eventHubNamespaceName
    eventHubName: dataPlane.outputs.eventHubName
    apimSubscriptionKey: apimSubscriptionKey
    apimProbeSubscriptionKey: apimProbeSubscriptionKey
    tokensPerMinute: apimTokensPerMinute
    preserveLegacyProviderRouting: preserveLegacyProviderRouting
    usageObserver: apimUsageObserver
    legacyObserverRoutingEnabled: apimUsageObserverLegacyRoutingEnabled
    employeeTenantId: employeeTenantId
    employeeClientId: employeeClientId
    employeeAudience: employeeAudience
    employeeTokensPerMinute: employeeTokensPerMinute
    ledgerTableEndpoint: dataPlane.outputs.ledgerTableEndpoint
    ledgerTableName: ledgerTableName
    ledgerTableResourceId: dataPlane.outputs.ledgerTableResourceId
    routeTableResourceId: dataPlane.outputs.routeTableResourceId
    credentialVaultResourceId: dataPlane.outputs.credentialVaultResourceId
    platformGovernanceReaderPrincipalIds: concat(
      [dataPlane.outputs.apiPrincipalId],
      provisionControlPlane ? [controlPlane!.outputs.principalId] : []
    )
    employeeOrgId: employeeOrgId
    employeeOrgName: employeeOrgName
    employeeDepartmentMap: employeeDepartmentMap
    employeeClientMap: employeeClientMap
    employeeSurfaceMap: employeeSurfaceMap
    subscriptionAgentMap: subscriptionAgentMap
    appInsightsName: dataPlane.outputs.applicationInsightsName
    appInsightsResourceGroupName: platformResourceGroup.name
  }
}

module controlPlane 'modules/control-plane-function.bicep' = if (provisionControlPlane) {
  name: 'turnstile-control-plane-function'
  scope: platformResourceGroup
  params: {
    location: location
    resourcePrefix: resourcePrefix
    suffix: suffix
    virtualNetworkName: 'vnet-${resourcePrefix}-${suffix}'
    functionSubnetName: 'snet-flex-control'
    keyVaultName: dataPlane.outputs.keyVaultName
    credentialVaultName: dataPlane.outputs.credentialVaultName
    databaseUrlSecretUri: dataPlane.outputs.databaseUrlSecretUri
    apimProbeSubscriptionKeySecretUri: dataPlane.outputs.apimProbeSubscriptionKeySecretUri
    credentialEncryptionKeySecretUri: dataPlane.outputs.credentialEncryptionKeySecretUri
    applicationInsightsConnectionString: dataPlane.outputs.applicationInsightsConnectionString
    apimResourceGroupName: effectiveApimResourceGroupName
    apimName: effectiveApimName
    apimApiId: apimApiId
    apimProductId: apimProductId
    probeSubscriptionId: apimProbeSubscriptionId
    apimGatewayUrl: effectiveGatewayApiPath
    regressionModelKey: apimRegressionModelKey
    usageObserverUrl: apimUsageObserver.url
    usageObserverKeyNamedValue: apimUsageObserver.keyNamedValue
    subscriptionAgentMap: subscriptionAgentMap
    publicationWorkerEnabled: controlPlaneEnabled
    releaseWorkerEnabled: gatewayReleaseWorkerEnabled
    applicationProvisioningEnabled: gatewayApplicationProvisioningEnabled
    databricksOAuthEnabled: databricksOAuthEnabled
    applicationDefaultMonthlyTokenLimit: gatewayApplicationDefaultMonthlyTokenLimit
    applicationDefaultTokensPerMinute: gatewayApplicationDefaultTokensPerMinute
    eventHubNamespaceName: dataPlane.outputs.eventHubNamespaceName
    eventHubName: dataPlane.outputs.eventHubName
    ledgerStorageName: dataPlane.outputs.ledgerStorageName
    ledgerTableName: ledgerTableName
    ledgerTableEndpoint: dataPlane.outputs.ledgerTableEndpoint
    directorySource: directoryEmptyInitializationAllowed ? 'database' : 'legacy'
    directoryExpectedCoreDigest: directoryExpectedCoreDigest
    apiPrincipalId: dataPlane.outputs.apiPrincipalId
  }
}

module controlPlaneApimRbac 'modules/control-plane-apim-rbac.bicep' = if (provisionControlPlane) {
  name: 'turnstile-control-plane-apim-rbac-${take(suffix, 13)}'
  scope: resourceGroup(effectiveApimResourceGroupName)
  params: {
    apimName: effectiveApimName
    controlPlanePrincipalId: controlPlane!.outputs.principalId
    databricksOAuthEnabled: databricksOAuthEnabled
  }
}

module publisherObserverKeyAccess 'modules/observer-named-value-rbac.bicep' = if (provisionControlPlane && !empty(apimUsageObserver.keyNamedValue)) {
  name: 'turnstile-publisher-observer-key-${take(suffix, 13)}'
  scope: resourceGroup(effectiveApimResourceGroupName)
  params: {
    apimName: effectiveApimName
    observerKeyNamedValue: apimUsageObserver.keyNamedValue
    publisherPrincipalId: controlPlane!.outputs.principalId
  }
}

module applicationKeyManagementRbac 'modules/application-key-management-rbac.bicep' = if (gatewayApplicationKeyManagementEnabled) {
  name: 'turnstile-application-key-management-rbac-${take(suffix, 13)}'
  scope: resourceGroup(effectiveApimResourceGroupName)
  params: {
    apimName: effectiveApimName
    apiPrincipalIds: [
      dataPlane.outputs.apiPrincipalId
    ]
  }
}

module runtimeDiagnosticRbac 'modules/runtime-diagnostic-rbac.bicep' = {
  name: 'turnstile-runtime-diagnostic-rbac-${take(suffix, 13)}'
  scope: resourceGroup(effectiveApimResourceGroupName)
  params: {
    apimName: effectiveApimName
    probeSubscriptionId: apimProbeSubscriptionId
    apiPrincipalIds: concat([
      dataPlane.outputs.apiPrincipalId
    ], provisionControlPlane ? [controlPlane!.outputs.principalId] : [])
  }
  dependsOn: [
    apimIntegration
  ]
}

var apimServiceContributorRoleDefinitionId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '312a565d-c81f-4fd8-895a-4e21e48d571c')

resource apiSubscriptionApimContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(subscription().id, resourceGroupName, 'api-apim-service-contributor')
  properties: {
    principalId: dataPlane.outputs.apiPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: apimServiceContributorRoleDefinitionId
  }
}

resource controlPlaneSubscriptionApimContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (provisionControlPlane) {
  name: guid(subscription().id, resourceGroupName, 'control-plane-apim-service-contributor')
  properties: {
    principalId: controlPlane!.outputs.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: apimServiceContributorRoleDefinitionId
  }
}

output resourceGroupName string = platformResourceGroup.name
output apimName string = effectiveApimName
output apimResourceGroupName string = effectiveApimResourceGroupName
output apimPrincipalId string = effectiveApimPrincipalId
output apimApiId string = apimApiId
output apimProbeSubscriptionId string = apimProbeSubscriptionId
output apiPrincipalId string = dataPlane.outputs.apiPrincipalId
output runtimeDiagnosticScope string = runtimeDiagnosticRbac.outputs.probeScope
output publisherProbeScope string = provisionControlPlane ? runtimeDiagnosticRbac.outputs.probeScope : ''
output observerAdapterKeyNamedValueName string = observerAdapterKeyNamedValueName
output postgresServerName string = dataPlane.outputs.postgresServerName
output eventHubNamespaceName string = dataPlane.outputs.eventHubNamespaceName
output applicationInsightsName string = dataPlane.outputs.applicationInsightsName
output appServicePlanName string = dataPlane.outputs.appServicePlanName
output telemetryFunctionPlanName string = dataPlane.outputs.telemetryFunctionPlanName
output telemetryDeploymentContainerName string = dataPlane.outputs.telemetryDeploymentContainerName
output apiName string = dataPlane.outputs.apiName
output apiUrl string = dataPlane.outputs.apiUrl
output telemetryFunctionName string = dataPlane.outputs.functionName
output apimGatewayUrl string = effectiveApimGatewayUrl
output gatewayApiPath string = effectiveGatewayApiPath
output controlPlaneFunctionName string = provisionControlPlane ? controlPlane!.outputs.functionName : ''
output publisherQueueOrigin string = provisionControlPlane ? controlPlane!.outputs.publisherQueueOrigin : ''
output controlPlanePrincipalId string = provisionControlPlane ? controlPlane!.outputs.principalId : ''
output controlPlaneFunctionPlanName string = provisionControlPlane ? controlPlane!.outputs.appServicePlanName : ''
output controlPlaneDeploymentContainerName string = provisionControlPlane ? controlPlane!.outputs.deploymentContainerName : ''
