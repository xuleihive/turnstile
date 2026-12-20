import { infiniteQueryOptions, queryOptions, type QueryClient } from "@tanstack/react-query"

import { cachePolicies } from "../../api/cache-policies"
import { userSettingsApi } from "../../api/user-settings"
import type { BudgetDirectoryPeople } from "../../lib/budget-directory"
import { availabilityRefetchInterval } from "../../lib/model-availability"
import { resolveTimezone } from "../../lib/timezone"
import { usageFacetWindow, usageSelection } from "../../lib/usage-filter-scope"
import { dataSource, usageWindow, type UsageWindowRange } from "./api"
import type {
  DistributionDimension,
  GatewayApplicationBudget,
  GatewayApplicationDetail,
  GatewayApplicationList,
  ModelRegistry,
  PeopleBudgetFilter,
  TokenBudgetBulkResult,
  TokenBudgetBulkWrite,
  TokenBudgetItem,
  TokenBudgetPeopleResponse,
  TokenBudgetResponse,
  TrendDimension,
  UsageFilters,
  UsageDirectoryStatus,
} from "./types"

const DAY_MS = 24 * 60 * 60 * 1000

type UsageScope = {
  days: UsageWindowRange
  window?: Pick<UsageFilters, "from" | "to">
  organizationId: string[] | null
  departmentId: string[] | null
  projectId: string[] | null
  agentId: string[] | null
  modelId: string[] | null
  userId: string[] | null
  runtime: string[] | null
  statusCode: number | null
  directoryStatus: UsageDirectoryStatus[] | null
}

function scopeFromFilters(filters: UsageFilters, windowMode: "rolling" | "fixed" = "rolling"): UsageScope {
  const duration = Date.parse(filters.to) - Date.parse(filters.from)
  const selection = (value: string | string[] | undefined) => {
    const normalized = usageSelection(value)
    return normalized.length ? normalized : null
  }
  return {
    days: filters.range ?? Math.max(1, Math.round(duration / DAY_MS)),
    ...(windowMode === "fixed" ? { window: { from: filters.from, to: filters.to } } : {}),
    organizationId: selection(filters.organization_id),
    departmentId: selection(filters.department_id),
    projectId: selection(filters.project_id),
    agentId: selection(filters.agent_id),
    modelId: selection(filters.model_id),
    userId: selection(filters.user_id),
    // Sorted so two selections of the same channel share one cache entry regardless of the
    // order the registry happened to return its runtimes in.
    runtime: filters.runtime?.length ? [...filters.runtime].sort() : null,
    statusCode: filters.status_code ?? null,
    directoryStatus: filters.directory_status?.length
      ? [...new Set(filters.directory_status)].sort() : null,
  }
}

function filtersFromScope(scope: UsageScope): UsageFilters {
  return {
    ...(scope.window ?? usageWindow(scope.days)),
    organization_id: scope.organizationId ?? undefined,
    department_id: scope.departmentId ?? undefined,
    project_id: scope.projectId ?? undefined,
    agent_id: scope.agentId ?? undefined,
    model_id: scope.modelId ?? undefined,
    user_id: scope.userId ?? undefined,
    runtime: scope.runtime ?? undefined,
    status_code: scope.statusCode ?? undefined,
    directory_status: scope.directoryStatus ?? undefined,
  }
}

export function withWindowDays(filters: UsageFilters, days: number, windowMode: "rolling" | "fixed" = "rolling"): UsageFilters {
  if (windowMode === "fixed") return { ...filters, from: new Date(Date.parse(filters.to) - days * DAY_MS).toISOString() }
  const scope = scopeFromFilters(filters)
  return filtersFromScope({ ...scope, days })
}

// Project is deliberately absent from every comparison below. It is the one attribution
// field no token carries -- the APIM policy writes `x-project-id: unattributed` outright
// -- so it can only be asserted per request by the caller. Measured on 90 days of
// production traffic, 98.8% of tokens have no project, so ranking by it ranks 1.2% of the
// spend. The filter and the column stay in the data path for customers who do send it.
export function trendDimensionForFilters(filters: UsageFilters): TrendDimension {
  if (usageSelection(filters.agent_id).length || usageSelection(filters.user_id).length) return "model"
  if (usageSelection(filters.department_id).length) return "agent"
  return "department"
}

export const finopsKeys = {
  all: ["finops"] as const,
  entities: ["reference", "enterprise-entities"] as const,
  queryEntities: (filters: UsageFilters) => ["reference", "enterprise-query-entities", scopeFromFilters(usageFacetWindow(filters))] as const,
  registry: ["reference", "model-registry"] as const,
  modelAvailability: ["model-platform", "model-availability"] as const,
  modelRouters: ["model-platform", "model-routers"] as const,
  modelRouterCatalog: ["model-platform", "model-router-catalog"] as const,
  assignedModelRouters: (userId: string) => ["model-platform", "assigned-model-routers", userId] as const,
  modelRouterPeople: (
    routerId: string,
    departmentId: string,
    query: string,
    offset: number,
    limit: number,
  ) => ["model-platform", "model-router-people", routerId, departmentId, query, offset, limit] as const,
  modelRouter: (id: string) => ["model-platform", "model-router", id] as const,
  modelBackendPool: (id: string) => ["model-platform", "model-backend-pool", id] as const,
  modelBackendPools: ["model-platform", "model-backend-pools"] as const,
  modelBackendPoolCandidates: (id: string) => ["model-platform", "model-pool-candidates", id] as const,
  gatewayPublications: ["control-plane", "gateway-publications"] as const,
  gatewayPublication: (id: string) => ["control-plane", "gateway-publication", id] as const,
  gatewayProgramUpgradePreview: (id: string) => ["control-plane", "gateway-program-upgrade-preview", id] as const,
  gatewayReleases: ["control-plane", "gateway-releases"] as const,
  gatewayRelease: (id: string) => ["control-plane", "gateway-release", id] as const,
  gatewayReleaseDiff: (id: string, againstId: string | null) => ["control-plane", "gateway-release-diff", id, againstId] as const,
  gatewayReleaseIntegrity: (id: string) => ["control-plane", "gateway-release-integrity", id] as const,
  gatewayReleaseRollbackPreview: (id: string) => ["control-plane", "gateway-release-rollback-preview", id] as const,
  gatewayReleaseOperation: (id: string) => ["control-plane", "gateway-release-operation", id] as const,
  gatewayApplications: ["application-access", "applications"] as const,
  gatewayApplication: (id: string) => ["application-access", "application", id] as const,
  gatewayApplicationUsageActivity: (
    id: string,
    scope: UsageScope,
    interval: "day" | "week",
    timezone: string,
  ) => ["application-access", "application", id, "usage-activity", interval, timezone, scope] as const,
  executiveOverview: (scope: UsageScope) => ["finops", "executive-overview", scope] as const,
  distribution: (scope: UsageScope, dimension: DistributionDimension, splitBy?: DistributionDimension) =>
    ["finops", "distribution", dimension, splitBy ?? null, scope] as const,
  requests: (scope: UsageScope) => ["finops", "requests", scope] as const,
  requestPages: (scope: UsageScope) => ["finops", "requests", scope, "pages"] as const,
  // The server buckets by timezone, so the zone is part of the response identity rather than a
  // display option that could be reapplied to a cached UTC result.
  usageActivity: (scope: UsageScope, interval: "hour" | "day" | "week", timezone: string) =>
    ["finops", "usage-activity", interval, timezone, scope] as const,
  anomalies: (scope: UsageScope) => ["finops", "anomalies", scope] as const,
  anomalyRules: ["finops", "anomaly-rules"] as const,
  trends: (scope: UsageScope, groupBy: TrendDimension, interval: "hour" | "day" | "week", timezone: string) =>
    ["finops", "trends", groupBy, interval, timezone, scope] as const,
  requestDetail: (requestId: string) => ["finops", "request-detail", requestId] as const,
  budgets: (period: string) => ["finops", "budgets", period] as const,
  peopleBudgets: (
    period: string,
    departmentId: string,
    query: string,
    status: PeopleBudgetFilter,
    offset: number,
    limit: number,
  ) => ["finops", "budgets", "people", period, departmentId, query, status, offset, limit] as const,
}

function registryQuery() {
  return queryOptions({
    queryKey: finopsKeys.registry,
    queryFn: dataSource.registry,
    ...cachePolicies.aggregate,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  })
}

export async function storeRegistry(
  queryClient: QueryClient,
  update: ModelRegistry | ((current: ModelRegistry | undefined) => ModelRegistry | undefined),
) {
  await queryClient.cancelQueries({ queryKey: finopsKeys.registry })
  let legacyTopology = false
  queryClient.setQueryData<ModelRegistry>(finopsKeys.registry, current => {
    const registry = typeof update === "function" ? update(current) : update
    if (!registry) return undefined
    legacyTopology = registry.apim_target_topology_available === true
      && registry.apim_target_topology == null
    return legacyTopology && current?.apim_target_topology
      ? { ...registry, apim_target_topology: current.apim_target_topology }
      : registry
  })
  if (legacyTopology) void queryClient.invalidateQueries({ queryKey: finopsKeys.registry })
}

export async function storeGatewayName(queryClient: QueryClient, id: string, name: string) {
  await storeRegistry(queryClient, current => current ? {
    ...current,
    gateways: current.gateways.map(gateway => gateway.id === id ? { ...gateway, name: name.trim() } : gateway),
    runtimes: current.runtimes.map(runtime => runtime.gateway_profile_id === id
      ? { ...runtime, gateway_name: name.trim() } : runtime),
  } : undefined)
  void queryClient.invalidateQueries({ queryKey: finopsKeys.registry })
}

export async function storeGatewayDeploymentName(queryClient: QueryClient, id: string, name: string) {
  await storeRegistry(queryClient, current => current?.apim_target_topology ? {
    ...current,
    apim_target_topology: {
      ...current.apim_target_topology,
      items: current.apim_target_topology.items.map(target => ({
        ...target,
        deployments: target.deployments.map(entry => entry.deployment.id === id
          ? { ...entry, deployment: { ...entry.deployment, display_name: name.trim() } } : entry),
      })),
    },
  } : current)
  void queryClient.invalidateQueries({ queryKey: finopsKeys.registry })
}

export function applicationBudgetPending(budget: GatewayApplicationBudget | null | undefined) {
  return budget?.policy_pending === true || budget?.tpm_sync_status === "pending"
}

export async function storeGatewayApplicationBudget(queryClient: QueryClient, application: GatewayApplicationDetail) {
  const queryKey = finopsKeys.gatewayApplication(application.id)
  await Promise.all([
    queryClient.cancelQueries({ queryKey, exact: true }),
    queryClient.cancelQueries({ queryKey: finopsKeys.gatewayApplications, exact: true }),
  ])
  queryClient.setQueryData(queryKey, application)
  queryClient.setQueryData<GatewayApplicationList>(finopsKeys.gatewayApplications, current => current ? {
    ...current,
    items: current.items.map(item => item.id === application.id ? { ...item, budget: application.budget } : item),
  } : current)
  void queryClient.invalidateQueries({ queryKey: finopsKeys.gatewayApplications, exact: true })
  void queryClient.invalidateQueries({ queryKey, exact: true })
}

function includesBudgetDepartment(key: readonly unknown[], departmentId: string) {
  return key[4] === departmentId || (key[4] === "directory-scope"
    && Array.isArray(key[5]) && key[5].includes(departmentId))
}

export function invalidatePeopleBudgetDepartment(
  queryClient: QueryClient, period: string, departmentId: string,
) {
  return queryClient.invalidateQueries({
    queryKey: ["finops", "budgets", "people", period],
    predicate: query => includesBudgetDepartment(query.queryKey, departmentId),
  })
}

export async function storePeopleModelPolicy(
  queryClient: QueryClient,
  period: string,
  write: TokenBudgetBulkWrite,
  result: TokenBudgetBulkResult,
) {
  if (write.model_ids == null || result.period !== period || result.department_id !== write.department_id
    || result.updated_count === 0 || result.model_policy_updated_count !== result.updated_count
    || (write.selection === "ids" && result.updated_count !== new Set(write.user_ids).size)) return
  const peopleKey = ["finops", "budgets", "people", period]
  const matches = (query: { queryKey: readonly unknown[] }) =>
    includesBudgetDepartment(query.queryKey, write.department_id)
  await Promise.all([
    queryClient.cancelQueries({ queryKey: peopleKey, predicate: matches }),
    queryClient.cancelQueries({ queryKey: finopsKeys.budgets(period) }),
  ])
  const wholeDepartment = write.selection === "all_matching" && !write.query && write.status === "all"
  const validAggregateIds = write.query ? [] : queryClient.getQueriesData<BudgetDirectoryPeople>({
    queryKey: [...peopleKey, "directory-scope"],
    predicate: query => matches(query) && !query.state.isInvalidated && query.state.status === "success",
  }).flatMap(([, data]) => data?.departments
    .filter(department => department.department_id === write.department_id)
    .flatMap(department => department.items.filter(item => write.status === "all"
      || (write.status === "assigned"
        ? (item.budget_mode === "usd" ? item.usd_limit != null : item.token_limit != null)
        : item.status === write.status)).map(item => item.scope_id)) ?? [])
  const userIds = new Set(write.selection === "ids" ? write.user_ids
    : [...validAggregateIds, ...queryClient.getQueriesData<TokenBudgetPeopleResponse>({
      queryKey: [...peopleKey, write.department_id],
      predicate: query => !query.state.isInvalidated && query.state.status === "success",
    }).flatMap(([key, data]) =>
      key[5] === (write.query ?? "") && key[6] === write.status
        ? data?.items.map(item => item.scope_id) ?? [] : [])])
  const updateItems = (items: TokenBudgetItem[]) => items.map(item =>
    item.scope_type === "user" && item.parent_scope_id === write.department_id
      && (wholeDepartment || userIds.has(item.scope_id))
      ? { ...item, model_policy_configured: true, allowed_model_ids: [...write.model_ids!] } : item)
  queryClient.setQueriesData<TokenBudgetPeopleResponse | BudgetDirectoryPeople>({
    queryKey: peopleKey, predicate: matches,
  }, current => {
    if (!current) return current
    if ("departments" in current) return {
      ...current, items: updateItems(current.items),
      departments: current.departments.map(department => ({
        ...department, items: updateItems(department.items),
      })),
    }
    return { ...current, items: updateItems(current.items) }
  })
  queryClient.setQueriesData<TokenBudgetResponse>({ queryKey: finopsKeys.budgets(period) }, current => current ? {
    ...current, items: updateItems(current.items),
  } : current)
}

export const finopsQueries = {
  entities: () => queryOptions({
    queryKey: finopsKeys.entities,
    queryFn: dataSource.entities,
    ...cachePolicies.reference,
  }),
  queryEntities: (filters: UsageFilters) => queryOptions({
    queryKey: finopsKeys.queryEntities(filters),
    queryFn: () => dataSource.queryEntities(usageFacetWindow(filters)),
    ...cachePolicies.reference,
  }),
  registry: registryQuery,
  modelAvailability: (userId?: string) => queryOptions({
    queryKey: userId ? ["user-settings", userId, "model-availability"] as const : finopsKeys.modelAvailability,
    queryFn: userId ? userSettingsApi.modelAvailability : dataSource.modelAvailability,
    retry: false,
    staleTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: (query) => availabilityRefetchInterval(query.state.data?.items, query.state.error),
  }),
  modelRouters: () => queryOptions({
    queryKey: finopsKeys.modelRouters,
    queryFn: dataSource.modelRouters,
    ...cachePolicies.aggregate,
  }),
  modelRouterCatalog: () => queryOptions({
    queryKey: finopsKeys.modelRouterCatalog,
    queryFn: dataSource.modelRouterCatalog,
    ...cachePolicies.aggregate,
  }),
  modelRouterPeople: (
    routerId: string,
    departmentId: string,
    query: string,
    offset: number,
    limit: number,
  ) => queryOptions({
    queryKey: finopsKeys.modelRouterPeople(routerId, departmentId, query, offset, limit),
    queryFn: () => dataSource.modelRouterPeople(routerId, { departmentId, query, offset, limit }),
    enabled: Boolean(routerId),
    ...cachePolicies.aggregate,
  }),
  assignedModelRouters: (userId: string) => queryOptions({
    queryKey: finopsKeys.assignedModelRouters(userId),
    queryFn: () => dataSource.assignedModelRouters(userId),
    enabled: Boolean(userId),
    ...cachePolicies.aggregate,
  }),
  modelRouter: (id: string | null) => queryOptions({
    queryKey: finopsKeys.modelRouter(id ?? ""),
    queryFn: () => dataSource.modelRouter(id!),
    enabled: Boolean(id),
    ...cachePolicies.aggregate,
  }),
  modelBackendPools: () => queryOptions({
    queryKey: finopsKeys.modelBackendPools,
    queryFn: dataSource.modelBackendPools,
    ...cachePolicies.aggregate,
  }),
  modelBackendPoolCandidates: (id: string | null) => queryOptions({
    queryKey: finopsKeys.modelBackendPoolCandidates(id ?? ""),
    queryFn: () => dataSource.modelBackendPoolCandidates(id!),
    enabled: Boolean(id),
    retry: false,
    ...cachePolicies.aggregate,
  }),
  modelBackendPool: (id: string | null) => queryOptions({
    queryKey: finopsKeys.modelBackendPool(id ?? ""),
    queryFn: () => dataSource.modelBackendPool(id!),
    enabled: Boolean(id),
    ...cachePolicies.aggregate,
  }),
  gatewayPublication: (id: string | null) => queryOptions({
    queryKey: finopsKeys.gatewayPublication(id ?? ""),
    queryFn: () => dataSource.gatewayPublication(id!),
    enabled: Boolean(id && !id.startsWith("submitting:")),
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchIntervalInBackground: true,
    refetchInterval: (query) => {
      const status = query.state.data?.status
      return status && !["active", "failed", "awaiting_authorization", "rolled_back", "superseded"].includes(status)
        ? 2_000
        : false
    },
  }),
  gatewayProgramUpgradePreview: (id: string | null) => queryOptions({
    queryKey: finopsKeys.gatewayProgramUpgradePreview(id ?? ""),
    queryFn: () => dataSource.gatewayProgramUpgradePreview(id!),
    enabled: Boolean(id),
    retry: false,
    staleTime: 0,
    refetchOnMount: "always",
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  }),
  apimTargetTopologies: () => queryOptions({
    ...registryQuery(),
    select: (registry: ModelRegistry) => registry.apim_target_topology ?? null,
  }),
    gatewayPublications: () => queryOptions({
      queryKey: finopsKeys.gatewayPublications,
      queryFn: dataSource.gatewayPublications,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      refetchInterval: (query) => query.state.data?.items.some(
        (item) => !["active", "failed", "awaiting_authorization", "rolled_back", "superseded"].includes(item.status),
      ) ? 2_000 : false,
      ...cachePolicies.aggregate,
    }),
  gatewayReleases: () => queryOptions({
    queryKey: finopsKeys.gatewayReleases,
    queryFn: dataSource.gatewayReleases,
    ...cachePolicies.aggregate,
    refetchIntervalInBackground: true,
    refetchInterval: (query) => query.state.data?.items.some(
      (item) => item.role === "in_progress",
    ) ? 2_000 : false,
  }),
  gatewayRelease: (id: string | null) => queryOptions({
    queryKey: finopsKeys.gatewayRelease(id ?? ""),
    queryFn: () => dataSource.gatewayRelease(id!),
    enabled: Boolean(id),
    ...cachePolicies.aggregate,
    refetchIntervalInBackground: true,
    refetchInterval: (query) => query.state.data?.role === "in_progress" ? 2_000 : false,
  }),
  gatewayReleaseDiff: (id: string | null, againstId: string | null = null) => queryOptions({
    queryKey: finopsKeys.gatewayReleaseDiff(id ?? "", againstId),
    queryFn: () => dataSource.gatewayReleaseDiff(id!, againstId ?? undefined),
    enabled: Boolean(id),
    ...cachePolicies.aggregate,
  }),
  gatewayReleaseIntegrity: (id: string | null) => queryOptions({
    queryKey: finopsKeys.gatewayReleaseIntegrity(id ?? ""),
    queryFn: () => dataSource.gatewayReleaseIntegrity(id!),
    enabled: Boolean(id),
    ...cachePolicies.aggregate,
  }),
  gatewayReleaseRollbackPreview: (id: string | null, enabled = true) => queryOptions({
    queryKey: finopsKeys.gatewayReleaseRollbackPreview(id ?? ""),
    queryFn: () => dataSource.gatewayReleaseRollbackPreview(id!),
    enabled: Boolean(id) && enabled,
    staleTime: 0,
  }),
  gatewayReleaseOperation: (id: string | null) => queryOptions({
    queryKey: finopsKeys.gatewayReleaseOperation(id ?? ""),
    queryFn: () => dataSource.gatewayReleaseOperation(id!),
    enabled: Boolean(id),
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchIntervalInBackground: true,
    refetchInterval: (query) => {
      if (query.state.data?.worker_available === false) return false
      const status = query.state.data?.status
      return status && !["succeeded", "failed", "restored"].includes(status)
        ? 2_000
        : false
    },
  }),
  gatewayApplications: () => queryOptions({
    queryKey: finopsKeys.gatewayApplications,
    queryFn: dataSource.gatewayApplications,
    ...cachePolicies.aggregate,
    refetchIntervalInBackground: true,
    refetchInterval: query => query.state.data?.items.some(item => applicationBudgetPending(item.budget))
      ? 10_000 : false,
  }),
  gatewayApplication: (id: string | null) => queryOptions({
    queryKey: finopsKeys.gatewayApplication(id ?? ""),
    queryFn: () => dataSource.gatewayApplication(id!),
    enabled: Boolean(id),
    ...cachePolicies.aggregate,
    refetchIntervalInBackground: true,
    refetchInterval: (query) => {
      const budget = query.state.data?.budget
      return budget && (applicationBudgetPending(budget)
        || query.state.status === "error") ? 10_000 : false
    },
  }),
  gatewayApplicationUsageActivity: (
    id: string,
    filters: UsageFilters,
    interval: "day" | "week",
    timezone: string,
  ) => {
    const scope = scopeFromFilters(filters)
    return queryOptions({
      queryKey: finopsKeys.gatewayApplicationUsageActivity(id, scope, interval, timezone),
      queryFn: () => dataSource.gatewayApplicationUsageActivity(
        id,
        filtersFromScope(scope),
        interval,
        timezone,
      ),
      ...cachePolicies.aggregate,
    })
  },
  executiveOverview: (filters: UsageFilters, windowMode: "rolling" | "fixed" = "rolling") => {
    const scope = scopeFromFilters(filters, windowMode)
    return queryOptions({
      queryKey: finopsKeys.executiveOverview(scope),
      queryFn: () => dataSource.executiveOverview(filtersFromScope(scope)),
      ...cachePolicies.aggregate,
    })
  },
  distribution: (filters: UsageFilters, dimension: DistributionDimension, splitBy?: DistributionDimension, windowMode: "rolling" | "fixed" = "rolling") => {
    const scope = scopeFromFilters(filters, windowMode)
    return queryOptions({
      queryKey: finopsKeys.distribution(scope, dimension, splitBy),
      queryFn: () => dataSource.distribution(filtersFromScope(scope), dimension, 30, splitBy),
      ...cachePolicies.aggregate,
    })
  },
  requests: (filters: UsageFilters, windowMode: "rolling" | "fixed" = "rolling", limit = 200) => {
    const scope = scopeFromFilters(filters, windowMode)
    return queryOptions({
      queryKey: limit === 200 ? finopsKeys.requests(scope) : [...finopsKeys.requests(scope), { limit }],
      queryFn: () => dataSource.requests(filtersFromScope(scope), limit),
      ...cachePolicies.requestList,
    })
  },
  requestPages: (filters: UsageFilters, windowMode: "rolling" | "fixed" = "rolling") => {
    const scope = scopeFromFilters(filters, windowMode)
    return infiniteQueryOptions({
      queryKey: finopsKeys.requestPages(scope),
      queryFn: ({ pageParam }) => dataSource.requestPage(filtersFromScope(scope), pageParam ?? undefined),
      initialPageParam: null as string | null,
      getNextPageParam: (lastPage) => lastPage.page.next_cursor,
      ...cachePolicies.requestList,
    })
  },
  anomalies: (filters: UsageFilters) => {
    const scope = scopeFromFilters(filters)
    return queryOptions({
      queryKey: finopsKeys.anomalies(scope),
      queryFn: () => dataSource.anomalies(filtersFromScope(scope), 100),
      ...cachePolicies.aggregate,
    })
  },
  anomalyRules: () => queryOptions({
    queryKey: finopsKeys.anomalyRules,
    queryFn: dataSource.anomalyRules,
    ...cachePolicies.aggregate,
  }),
  // The usage-over-time chart reads a server-side aggregate rather than the capped request page.
  // One global point per bucket lets the backend merge low-cardinality streamed Cache Read
  // metrics without pretending they can be attributed to a model or another business scope.
  usageActivity: (
    filters: UsageFilters,
    interval: "hour" | "day" | "week",
    timezone: string,
    windowMode: "rolling" | "fixed" = "rolling",
  ) => {
    const scope = scopeFromFilters(filters, windowMode)
    return queryOptions({
      queryKey: finopsKeys.usageActivity(scope, interval, timezone),
      queryFn: () => dataSource.trendPoints(filtersFromScope(scope), "none", interval, timezone),
      ...cachePolicies.aggregate,
    })
  },
  trends: (
    filters: UsageFilters,
    groupBy: TrendDimension,
    interval: "hour" | "day" | "week",
    timezone: string,
  ) => {
    const scope = scopeFromFilters(filters)
    return queryOptions({
      queryKey: finopsKeys.trends(scope, groupBy, interval, timezone),
      queryFn: () => dataSource.trendPoints(filtersFromScope(scope), groupBy, interval, timezone),
      ...cachePolicies.aggregate,
    })
  },
  requestDetail: (requestId: string) => queryOptions({
    queryKey: finopsKeys.requestDetail(requestId),
    queryFn: () => dataSource.requestDetail(requestId),
    enabled: requestId.length > 0,
    ...cachePolicies.requestDetail,
  }),
  budgets: (period: string) => queryOptions({
    queryKey: finopsKeys.budgets(period),
    queryFn: () => dataSource.budgets(period),
    ...cachePolicies.aggregate,
  }),
  peopleBudgets: (
    period: string,
    departmentId: string,
    query: string,
    status: PeopleBudgetFilter,
    offset: number,
    limit: number,
  ) => queryOptions({
    queryKey: finopsKeys.peopleBudgets(
      period,
      departmentId,
      query,
      status,
      offset,
      limit,
    ),
    queryFn: () => dataSource.peopleBudgets(
      period,
      departmentId,
      query,
      status,
      offset,
      limit,
    ),
    enabled: departmentId.length > 0,
    ...cachePolicies.aggregate,
  }),
}

export type PrefetchablePage =
  | "finops-overview"
  | "finops-analytics"
  | "finops-trends"
  | "finops-governance"
  | "finops-requests"
  | "finops-invoke"
  | "budgets"
  | "model-router"
  | "apim-native-routes"
  | "applications"
  | "models"

export function prefetchPage(
  queryClient: QueryClient,
  page: PrefetchablePage,
  filters: UsageFilters,
) {
  void queryClient.prefetchQuery(finopsQueries.entities())
  void queryClient.prefetchQuery(finopsQueries.registry())

  if (page === "model-router") {
    void queryClient.prefetchQuery(finopsQueries.modelRouters())
    void queryClient.prefetchQuery(finopsQueries.modelRouterCatalog())
  }

  if (page === "applications") {
    void queryClient.prefetchQuery(finopsQueries.gatewayApplications())
  }

  if (page === "finops-overview") {
    void queryClient.prefetchQuery(finopsQueries.executiveOverview(filters))
    void queryClient.prefetchQuery(finopsQueries.anomalyRules())
    void queryClient.prefetchQuery(finopsQueries.distribution(filters, "department"))
    void queryClient.prefetchQuery(finopsQueries.distribution(filters, "model"))
    void queryClient.prefetchQuery(finopsQueries.distribution(filters, "agent"))
    void queryClient.prefetchQuery(finopsQueries.distribution(filters, "user"))
    void queryClient.prefetchQuery(finopsQueries.distribution(filters, "runtime"))
    void queryClient.prefetchQuery(finopsQueries.requests(filters))
    void queryClient.prefetchQuery(finopsQueries.usageActivity(filters, "hour", resolveTimezone()))
  } else if (page === "finops-analytics") {
    // The page opens on the department cross-tab, and one split query serves both the
    // ranking and the stacked chart.
    void queryClient.prefetchQuery(finopsQueries.distribution(filters, "department", "model"))
    void queryClient.prefetchQuery(finopsQueries.distribution(filters, "model"))
    void queryClient.prefetchQuery(finopsQueries.requests(filters))
  } else if (page === "finops-trends") {
    void queryClient.prefetchQuery(finopsQueries.trends(filters, trendDimensionForFilters(filters), "hour", resolveTimezone()))
    void queryClient.prefetchQuery(finopsQueries.requests(filters))
  } else if (page === "finops-governance") {
    void queryClient.prefetchQuery(finopsQueries.anomalyRules())
    void queryClient.prefetchQuery(finopsQueries.requests(filters))
  } else if (page === "finops-requests") {
    void queryClient.prefetchQuery(finopsQueries.requests(filters))
  } else if (page === "budgets") {
    void queryClient.prefetchQuery(finopsQueries.budgets(new Date().toISOString().slice(0, 7)))
  }
}

export function invalidateFinOps(queryClient: QueryClient) {
  return queryClient.invalidateQueries({ queryKey: finopsKeys.all })
}
