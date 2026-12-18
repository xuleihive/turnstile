targetScope = 'resourceGroup'

param location string
param virtualNetworkName string
param provisionApimNetwork bool = false
@allowed(['Developer', 'StandardV2'])
param apimSkuName string
param resourcePrefix string
param suffix string

var apimOutboundIntegration = provisionApimNetwork && apimSkuName == 'StandardV2'
var apimVirtualNetworkInjection = provisionApimNetwork && apimSkuName == 'Developer'

resource apimOutboundSecurityGroup 'Microsoft.Network/networkSecurityGroups@2024-05-01' = if (apimOutboundIntegration) {
  name: 'nsg-${resourcePrefix}-apim-outbound-${suffix}'
  location: location
  properties: {
    securityRules: [
      {
        name: 'allow-key-vault-outbound'
        properties: {
          priority: 100
          direction: 'Outbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'VirtualNetwork'
          sourcePortRange: '*'
          destinationAddressPrefix: 'AzureKeyVault'
          destinationPortRange: '443'
        }
      }
    ]
  }
}

resource apimInjectionSecurityGroup 'Microsoft.Network/networkSecurityGroups@2024-05-01' = if (apimVirtualNetworkInjection) {
  name: 'nsg-${resourcePrefix}-apim-injection-${suffix}'
  location: location
  properties: {
    securityRules: [
      {
        name: 'allow-gateway-https-inbound'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'Internet'
          sourcePortRange: '*'
          destinationAddressPrefix: '10.42.4.0/27'
          destinationPortRange: '443'
        }
      }
      {
        name: 'allow-apim-management-inbound'
        properties: {
          priority: 110
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'ApiManagement'
          sourcePortRange: '*'
          destinationAddressPrefix: '10.42.4.0/27'
          destinationPortRange: '3443'
        }
      }
      {
        name: 'allow-load-balancer-inbound'
        properties: {
          priority: 120
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'AzureLoadBalancer'
          sourcePortRange: '*'
          destinationAddressPrefix: '10.42.4.0/27'
          destinationPortRange: '6390'
        }
      }
    ]
  }
}

// One owner for the complete subnet collection; reruns must not erase sibling subnets.
resource network 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: virtualNetworkName
  location: location
  properties: {
    addressSpace: { addressPrefixes: ['10.42.0.0/16'] }
    subnets: concat([
      {
        name: 'snet-flex-telemetry'
        properties: {
          addressPrefix: '10.42.3.0/27'
          delegations: [{ name: 'flex-consumption-delegation', properties: { serviceName: 'Microsoft.App/environments' } }]
        }
      }
      {
        name: 'snet-flex-control'
        properties: {
          addressPrefix: '10.42.3.32/27'
          delegations: [{ name: 'flex-consumption-delegation', properties: { serviceName: 'Microsoft.App/environments' } }]
        }
      }
      {
        name: 'snet-private-endpoints'
        properties: { addressPrefix: '10.42.2.0/24', privateEndpointNetworkPolicies: 'Disabled' }
      }
      {
        name: 'snet-api'
        properties: {
          addressPrefix: '10.42.3.64/27'
          delegations: [{ name: 'app-service-delegation', properties: { serviceName: 'Microsoft.Web/serverFarms' } }]
        }
      }
    ], apimOutboundIntegration ? [
      {
        name: 'snet-apim-outbound'
        properties: {
          addressPrefix: '10.42.3.96/27'
          networkSecurityGroup: { id: apimOutboundSecurityGroup!.id }
          delegations: [
            { name: 'apim-outbound-delegation', properties: { serviceName: 'Microsoft.Web/serverFarms' } }
          ]
        }
      }
    ] : [], apimVirtualNetworkInjection ? [
      {
        name: 'snet-apim-injection'
        properties: {
          addressPrefix: '10.42.4.0/27'
          networkSecurityGroup: { id: apimInjectionSecurityGroup!.id }
        }
      }
    ] : [])
  }
}

output apimSubnetId string = provisionApimNetwork ? resourceId(
  'Microsoft.Network/virtualNetworks/subnets', network.name,
  apimSkuName == 'Developer' ? 'snet-apim-injection' : 'snet-apim-outbound'
) : ''
output virtualNetworkName string = network.name
