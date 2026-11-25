targetScope = 'resourceGroup'

@description('Existing Control-plane AzureWebJobsStorage account.')
@minLength(3)
@maxLength(24)
param storageAccountName string

@description('System-assigned API principal ID from the original deployment outputs.')
@minLength(36)
@maxLength(36)
param apiPrincipalId string

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: storageAccountName
}

resource queueService 'Microsoft.Storage/storageAccounts/queueServices@2023-05-01' existing = {
  parent: storage
  name: 'default'
}

resource publisherWorkQueue 'Microsoft.Storage/storageAccounts/queueServices/queues@2023-05-01' = {
  parent: queueService
  name: 'publisher-work'
}

resource publisherWorkSender 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(publisherWorkQueue.id, apiPrincipalId, 'publisher-work-message-sender')
  scope: publisherWorkQueue
  properties: {
    principalId: apiPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a')
  }
}

output publisherQueueOrigin string = storage.properties.primaryEndpoints.queue
