import { useEffect, useId, useMemo, useRef, useState } from "react"
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query"
import {
  Activity,
  AlertTriangle,
  Bot,
  ChartPie,
  Building2,
  ChevronLeft,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  CircleDollarSign,
  Clock3,
  LayoutDashboard,
  LineChart,
  Network,
  PanelLeft,
  RefreshCw,
  Search,
  ShieldAlert,
  Timer,
  UserRound,
  Users,
  Workflow,
  X,
  Zap,
} from "lucide-react"
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ComposedChart,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts"

import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../../../components/ui/select"
import { Button } from "../../../components/ui/button"
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "../../../components/ui/dialog"
import { UsageActivityCard } from "../../../components/finops/usage-activity-card"
import { ChartSeriesLegend, useSeriesToggle } from "../../../components/finops/chart-legend"
import { CategoryAxisTick, categoryAxisWidth, categoryTickGutter, useChartWidthKey } from "../../../components/finops/category-axis"
import { ResizableGridTable } from "../../../components/ui/resizable-table"
import { FinOpsChartTooltip } from "../../../components/finops/chart-tooltip"
import { FilterMenuField } from "../../../components/finops/filter-menu-field"
import { AnomalyRuleManagement } from "./anomaly-rule-management"
import { AgentInvocation } from "./dashboard-invocation"
import {
  compact,
  currency,
  decimal,
  EmptyState,
  ErrorState,
  formatLatency,
  LoadingState,
  PanelTitle,
  requestCost,
} from "./dashboard-shared"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "../../../components/ui/dropdown-menu"
import { usageWindow, type UsageWindowRange } from "../api"
import { getIntlLocale, useLocale, type LocalePreference } from "../../../locales/index"
import { estimateRequestCost, hasModelPrices, priceRequests, requestCostCalculation } from "../../../lib/pricing"
import { useAuth } from "../../../providers/auth-provider"
import { finopsKeys, finopsQueries, trendDimensionForFilters } from "../queries"
import type {
  AnomalyRule,
  DistributionDimension,
  DistributionItem,
  EnterpriseEntityCatalog,
  ExecutiveTotals,
  ManagedModel,
  ModelRegistry,
  TrafficGenerationRequest,
  TrendApiResponse,
  TrendDimension,
  TrendMetric,
  UsageFilters,
  UsageAnomaly,
  UsageRequestDetail,
  UsageRequestSummary,
} from "../types"

type AnalyticsTab = "overview" | "analytics" | "trends" | "governance" | "requests" | "invoke"
export type FinOpsScope = Omit<UsageFilters, "from" | "to">
type RankingLimit = 5 | 10 | 20

const rankingLimits: RankingLimit[] = [5, 10, 20]

const pageHeaders: Record<AnalyticsTab, { title: string; icon: typeof Activity }> = {
  overview: { title: "管理总览", icon: LayoutDashboard },
  analytics: { title: "用量分布", icon: ChartPie },
  trends: { title: "使用趋势", icon: LineChart },
  governance: { title: "异常治理", icon: ShieldAlert },
  requests: { title: "请求追踪", icon: Activity },
  invoke: { title: "调用测试", icon: Zap },
}

function providerOutcomeLabel(outcome: UsageRequestSummary["provider_outcome"]): string {
  switch (outcome) {
    case "completed": return "成功"
    case "failed": return "失败"
    case "interrupted": return "流式传输中断"
    case "incomplete": return "流式响应未完成"
    default: return "未知"
  }
}

// Mirrors the backend RECONCILIATION_LOOKBACK_HOURS setting: past this age the gateway telemetry is
// no longer scanned, so an unmeasured request will never receive its real token counts.
const RECONCILIATION_LOOKBACK_HOURS = 24

// A request whose usage was never measured carries placeholder zeros until reconciliation backfills
// the real counts, so those zeros must never be rendered as if they were observed values.
function usageState(unmeasured: boolean, timestamp: string) {
  if (!unmeasured) return "measured" as const
  const withinLookback = Date.now() - new Date(timestamp).getTime() < RECONCILIATION_LOOKBACK_HOURS * 3_600_000
  return withinLookback ? ("pending" as const) : ("unavailable" as const)
}

export function FinOpsDashboard({
  initialTab = "overview",
  onToggleSidebar,
  days,
  scope,
  onDaysChange,
  onScopeChange,
  onOpenRequest,
}: {
  initialTab?: AnalyticsTab
  onToggleSidebar: () => void
  days: UsageWindowRange
  scope: FinOpsScope
  onDaysChange: (days: UsageWindowRange) => void
  onScopeChange: (scope: FinOpsScope) => void
  onOpenRequest: (requestId: string) => void
}) {
  const queryClient = useQueryClient()
  const [isRefreshing, setIsRefreshing] = useState(false)
  const tab = initialTab
  const header = pageHeaders[tab]
  const HeaderIcon = header.icon
  const entityQuery = useQuery(finopsQueries.entities())
  const registryQuery = useQuery(finopsQueries.registry())
  const filters = useMemo<UsageFilters>(() => ({ ...usageWindow(days), ...scope }), [days, scope])
  const entities = entityQuery.data
  const unpricedModels = registryQuery.data?.models.filter(model => model.enabled && !hasModelPrices(model)) ?? []
  const costAvailable = registryQuery.data != null && unpricedModels.length === 0
  const agents = entities?.agents ?? []
  const users = entities?.users.filter((item) => !scope.department_id || item.parent_id === scope.department_id) ?? []
  const updateScope = (patch: Partial<FinOpsScope>) => onScopeChange({ ...scope, ...patch })
  const activeFilterCount = Object.values(scope).filter(Boolean).length + (days === "month" ? 0 : 1)
  const refreshCurrentPage = async () => {
    setIsRefreshing(true)
    try {
      await Promise.all([
        queryClient.refetchQueries({ queryKey: finopsKeys.all, type: "active" }),
        queryClient.refetchQueries({ queryKey: finopsKeys.entities, type: "active" }),
        queryClient.refetchQueries({ queryKey: finopsKeys.registry, type: "active" }),
      ])
    } finally {
      setIsRefreshing(false)
    }
  }
  return <div className="finops-workspace">
    <header className="finops-header">
      <div><Button variant="ghost" size="icon-sm" className="finops-sidebar-trigger" aria-label="切换导航栏" title="切换导航栏" onClick={onToggleSidebar}><PanelLeft size={16} /></Button><span className="finops-header-icon"><HeaderIcon size={17} /></span><h1>{header.title}</h1></div>
      <Button variant="ghost" size="icon-sm" className="finops-header-refresh" aria-label="刷新当前页面数据" title="刷新当前页面数据" disabled={isRefreshing} onClick={() => void refreshCurrentPage()}><RefreshCw className={isRefreshing ? "spin" : undefined} size={15} /></Button>
    </header>
    {tab !== "invoke" && <div className="finops-filterbar">
      <FilterMenuField label="时间范围" showChevron icon={Clock3} value={String(days)} active={days !== "month"} allowAll={false} options={[{ value: "month", label: "本月" }, { value: "7", label: "近 7 天" }, { value: "30", label: "近 30 天" }, { value: "90", label: "近 90 天" }]} onChange={(next) => next && onDaysChange(next === "month" ? next : Number(next))} />
      {entities && <>
        <FilterMenuField label="组织" showLabel localizeOptions={false} icon={Building2} value={scope.organization_id} options={entities.organizations.map((item) => ({ value: item.id, label: item.name }))} onChange={(organization_id) => updateScope({ organization_id, department_id: undefined, agent_id: undefined, user_id: undefined })} />
        <FilterMenuField label="部门" showLabel localizeOptions={false} icon={Users} value={scope.department_id} options={entities.departments.map((item) => ({ value: item.id, label: item.name }))} onChange={(department_id) => updateScope({ department_id, agent_id: undefined, user_id: undefined })} />
        {/* No project filter. It is the one dimension no token carries -- the APIM policy
            writes it as `unattributed` outright -- so 98.8% of production tokens have
            none, and a control that narrows to 1.2% of the spend is a trap rather than a
            tool. `project_id` stays in the API and the schema for callers that do send
            it. */}
        <FilterMenuField label="智能体" showLabel localizeOptions={false} icon={Bot} value={scope.agent_id} options={agents.map((item) => ({ value: item.id, label: item.name }))} onChange={(agent_id) => updateScope({ agent_id })} />
        <FilterMenuField label="人员" showLabel localizeOptions={false} icon={UserRound} value={scope.user_id} options={users.map((item) => ({ value: item.id, label: item.name }))} onChange={(user_id) => updateScope({ user_id })} />
      </>}
      {activeFilterCount > 0 && <Button variant="ghost" size="sm" className="finops-clear" onClick={() => { onDaysChange("month"); onScopeChange({}) }}><X size={14} />重置</Button>}
    </div>}
    <div className="finops-scroll-region">
      {tab !== "invoke" && unpricedModels.length > 0 && <PricingCoverageNotice modelKeys={unpricedModels.map((model) => model.model_key)} />}
      <div className="finops-content">
        {(entityQuery.isLoading || registryQuery.isLoading) && <LoadingState label={tab === "invoke" ? "正在加载调用配置" : undefined} />}
        {(entityQuery.error || registryQuery.error) && <ErrorState error={entityQuery.error ?? registryQuery.error} />}
        {entities && registryQuery.data && tab === "overview" && <ExecutiveOverview filters={filters} costAvailable={costAvailable} />}
        {entities && registryQuery.data && tab === "analytics" && <ModelUsage filters={filters} costAvailable={costAvailable} />}
        {entities && registryQuery.data && tab === "trends" && <UsageTrends filters={filters} />}
        {entities && registryQuery.data && tab === "governance" && <Governance filters={filters} entities={entities} models={registryQuery.data.models} onOpenRequest={onOpenRequest} />}
        {entities && registryQuery.data && tab === "requests" && <RequestTrace filters={filters} models={registryQuery.data.models} />}
        {entities && registryQuery.data && tab === "invoke" && <AgentInvocation entities={entities} />}
      </div>
    </div>
  </div>
}

function PricingCoverageNotice({ modelKeys }: { modelKeys: string[] }) {
  const openModelPricing = () => {
    const url = new URL(window.location.href)
    url.searchParams.set("page", "models")
    url.searchParams.delete("cacheBust")
    window.location.assign(url)
  }
  return <div className="finops-pricing-warning" role="status">
    <CircleAlert size={18} />
    <div><p><b>成本尚未计价</b><span>{`${modelKeys.length} 个启用模型缺少输入或输出单价；相关 Token 尚未计入费用统计。`}</span></p><code>{modelKeys.join(" · ")}</code></div>
    <button type="button" onClick={openModelPricing}>设置自定义价格</button>
  </div>
}

function ExecutiveOverview({ filters, costAvailable: configuredCostAvailable }: { filters: UsageFilters; costAvailable: boolean }) {
  const overview = useQuery(finopsQueries.executiveOverview(filters))
  // The server rule engine evaluates over the complete filtered data set. Evaluating the
  // client-side rules here instead only ever saw the capped request page, so a threshold
  // could be breached across the window and still not fire.
  const anomalies = useQuery(finopsQueries.anomalies(filters))
  const departments = useQuery(finopsQueries.distribution(filters, "department"))
  const models = useQuery(finopsQueries.distribution(filters, "model"))
  const registry = useQuery(finopsQueries.registry())
  const agents = useQuery(finopsQueries.distribution(filters, "agent"))
  const users = useQuery(finopsQueries.distribution(filters, "user"))
  const runtimes = useQuery(finopsQueries.distribution(filters, "runtime"))
  if (overview.isLoading || anomalies.isLoading || departments.isLoading || models.isLoading || agents.isLoading || users.isLoading || runtimes.isLoading) return <LoadingState />
  if (overview.error || anomalies.error || departments.error || models.error || agents.error || users.error || runtimes.error) return <ErrorState error={overview.error ?? anomalies.error ?? departments.error ?? models.error ?? agents.error ?? users.error ?? runtimes.error} />
  if (!overview.data) return null
  const totals = overview.data.totals
  // The server value, not a sum over the 200-row request page. Summing the page made a
  // filtered subset able to exceed the unfiltered total -- selecting one channel scoped the
  // list under the cap and therefore counted every row, while "all" counted 200 of 442.
  // Missing half the rows is a far larger error than the unpriced rows the client-side
  // registry fallback used to patch, and the pricing warning card already surfaces those.
  const estimatedCost = totals.estimated_cost
  const unknownCost = (totals.cost_unavailable_requests ?? 0) > 0
  const unknownUsage = totals.usage_unavailable_requests ?? 0
  const costAvailable = (configuredCostAvailable && !unknownCost) || estimatedCost > 0
  const signals = (anomalies.data ?? []).slice(0, 5)
  const comparison = filters.range === "month" ? "较上月同期" : "较上期"
  const kpiPrecision = { minimumFractionDigits: 2, maximumFractionDigits: 2 }
  const kpiCompact = new Intl.NumberFormat(getIntlLocale(), {
    ...kpiPrecision, notation: "compact",
  })
  const formatKpiCount = (value: number) => {
    const parts = kpiCompact.formatToParts(value)
    const isCompact = parts.some(part => part.type === "compact")
    return parts.filter(part => isCompact || (part.type !== "decimal" && part.type !== "fraction"))
      .map(part => part.value).join("")
  }
  const kpiCurrency = new Intl.NumberFormat("en-US", {
    ...kpiPrecision, style: "currency", currency: "USD",
  })
  const kpiDecimal = new Intl.NumberFormat(getIntlLocale(), kpiPrecision)
  const latencyInSeconds = totals.average_latency_ms >= 1_000
  const latencyValue = kpiDecimal.format(latencyInSeconds
    ? totals.average_latency_ms / 1_000 : totals.average_latency_ms)
  return <div className="finops-grid">
    <section className="finops-kpis span-3">
      <Kpi label="总 Token" value={unknownUsage > 0 && unknownUsage === totals.total_requests
        ? "等待用量回填" : formatKpiCount(totals.total_tokens)}
        change={unknownUsage > 0 ? null : overview.data.changes_percent.total_tokens}
        note={unknownUsage > 0 ? "仅包含已确认用量" : undefined} comparison={comparison} icon={Zap} />
      <Kpi label="总调用次数" value={formatKpiCount(totals.total_requests)} change={overview.data.changes_percent.total_requests} comparison={comparison} icon={Activity} />
      <Kpi label="估算成本" value={!costAvailable ? "未计价" : kpiCurrency.format(estimatedCost)} change={null} note={unknownCost ? "仅包含已计价请求" : costAvailable ? "按入库时单价结算" : undefined} icon={CircleDollarSign} />
      <Kpi label="平均延迟" value={`${latencyValue} ${latencyInSeconds ? "s" : "ms"}`} change={overview.data.changes_percent.average_latency_ms} comparison={comparison} icon={Clock3} />
      <Kpi label="错误率" value={`${kpiDecimal.format(totals.error_rate)}%`} change={overview.data.changes_percent.error_rate} comparison={comparison} icon={ShieldAlert} />
    </section>
    <UsageActivityCard filters={filters} costAvailable={costAvailable} />
    <DistributionRankingPanel className="span-2" title="运行时用量结构" meta={`${runtimes.data?.items.length ?? 0} 个运行时`} items={runtimes.data?.items ?? []} costAvailable={costAvailable} metricMode="auto" emptyTitle="暂无运行时数据" emptyDetail="当前范围暂无用量数据。" />
    <section className="finops-panel"><PanelTitle title="重点治理信号" meta={`${signals.length} 项`} />{signals.length ? <div className="anomaly-list">{signals.map((item) => <div key={item.id}><span className={`anomaly-dot ${item.severity}`} /><div><b data-no-localize title={item.title}>{item.title}</b><p>{item.description}</p></div><strong>{item.actual_value.toFixed(1)}</strong></div>)}</div> : <EmptyState title="暂无异常" detail="当前范围未触发治理阈值。" />}</section>
    <DistributionRankingPanel className="overview-distribution-panel" title="部门用量结构" meta={`${departments.data?.items.length ?? 0} 个部门`} items={departments.data?.items ?? []} costAvailable={costAvailable} metricMode="auto" emptyTitle="暂无部门数据" emptyDetail="当前范围暂无用量数据。" />
    <DistributionRankingPanel className="overview-distribution-panel" title="模型用量结构" meta={`${new Set(models.data?.items.map(distributionKey) ?? []).size} 个模型`} items={withConnectionNames(models.data?.items ?? [], registry.data?.models)} costAvailable={costAvailable} metricMode="auto" emptyTitle="暂无模型数据" emptyDetail="当前范围暂无用量数据。" />
    <section className="finops-panel"><PanelTitle title="请求健康度" meta={`P95 ${formatLatency(totals.p95_latency_ms)}`} /><RequestHealthChart totals={totals} /></section>
    <div className="overview-ranking-grid span-3">
      <DistributionRankingPanel title="智能体 Token 排行" meta={`${agents.data?.items.length ?? 0} 个智能体`} items={agents.data?.items ?? []} costAvailable={costAvailable} metricMode="tokens" color="var(--chart-1)" emptyTitle="暂无智能体数据" emptyDetail="当前范围暂无用量数据。" />
      <DistributionRankingPanel title="人员 Token 排行" meta={`${users.data?.items.length ?? 0} 人`} items={users.data?.items ?? []} costAvailable={costAvailable} metricMode="tokens" color="var(--success)" emptyTitle="暂无人员数据" emptyDetail="当前范围暂无用量数据。" />
      <DistributionRankingPanel title="智能体调用次数排行" meta={`${agents.data?.items.length ?? 0} 个智能体`} items={agents.data?.items ?? []} costAvailable={costAvailable} metricMode="requests" color="var(--warning)" emptyTitle="暂无智能体数据" emptyDetail="当前范围暂无调用数据。" />
    </div>
  </div>
}

function Kpi({ label, value, change, comparison = "较上期", note, icon: Icon, localizeValue = true }: { label: string; value: string; change: number | null; comparison?: string; note?: string; icon: typeof Activity; localizeValue?: boolean }) {
  return <div><span className="finops-kpi-icon"><Icon size={16} /></span><label>{label}</label><strong>{localizeValue ? value : <span data-no-localize>{value}</span>}</strong><small className={change != null && change > 0 ? "up" : ""}>{note ?? (change == null ? "无上期数据" : `${change > 999 ? "> 999" : `${change > 0 ? "+" : ""}${change.toFixed(2)}`}% ${comparison}`)}</small></div>
}

function RankingLimitSelect({ value, onChange, label }: { value: RankingLimit; onChange: (value: RankingLimit) => void; label: string }) {
  const { locale } = useLocale()
  const displayCountLabel = rankingDisplayCountLabel(locale)
  return <Select value={String(value)} onValueChange={(next) => next && onChange(Number(next) as RankingLimit)}>
    <SelectTrigger size="sm" className="ranking-limit-trigger" aria-label={`${label} · ${displayCountLabel}`}><SelectValue>{rankingLimitLabel(locale, value)}</SelectValue></SelectTrigger>
    <SelectContent align="end" alignItemWithTrigger={false}>{rankingLimits.map((limit) => <SelectItem key={limit} value={String(limit)}>{rankingLimitLabel(locale, limit)}</SelectItem>)}</SelectContent>
  </Select>
}

function rankingLimitLabel(locale: LocalePreference, limit: RankingLimit) {
  if (locale === "en") return `Top ${limit}`
  if (locale === "ko") return `상위 ${limit}`
  if (locale === "ja") return `上位 ${limit}`
  return `前 ${limit}`
}

function rankingDisplayCountLabel(locale: LocalePreference) {
  if (locale === "en") return "Items shown"
  if (locale === "ko") return "표시 개수"
  if (locale === "ja") return "表示件数"
  if (locale === "zh-TW") return "顯示數量"
  return "显示数量"
}

/* Both charts read the server's window aggregate. They used to count a capped 200-row page,
   which silently drew a histogram of the most recent 200 requests under a full-window label. */
function RequestHealthChart({ totals }: { totals: ExecutiveTotals | undefined }) {
  const clientErrors = totals?.client_error_requests ?? 0
  const gatewayErrors = totals?.server_error_requests ?? 0
  const streamErrors = Math.max((totals?.failed_requests ?? 0) - clientErrors - gatewayErrors, 0)
  const data = [
    { name: "成功", value: totals?.success_requests ?? 0, color: "var(--chart-1)" },
    { name: "客户端错误", value: clientErrors, color: "var(--warning)" },
    { name: "网关错误", value: gatewayErrors, color: "var(--destructive)" },
    { name: "流式调用失败", value: streamErrors, color: "var(--destructive)" },
  ].filter((item) => item.value > 0)
  if (data.length === 0) return <EmptyState title="暂无请求" detail="当前范围暂无调用数据。" />
  return <div className="request-health-chart finops-chart-surface">
    <ResponsiveContainer width="100%" height="100%">
      <BarChart data={data} margin={{ left: 0, right: 8, top: 12, bottom: 0 }}>
        <CartesianGrid vertical={false} stroke="var(--border)" />
        <XAxis dataKey="name" tickLine={false} axisLine={false} tickMargin={8} />
        <YAxis tickLine={false} axisLine={false} tickMargin={8} width={40} allowDecimals={false} />
        <Tooltip cursor={false} content={<FinOpsChartTooltip nameFormatter={() => "请求数"} valueFormatter={(value) => `${Number(value).toLocaleString(getIntlLocale())} 次`} />} />
        <Bar dataKey="value" radius={[3, 3, 0, 0]} maxBarSize={56} isAnimationActive={false}>
          {data.map((item) => <Cell key={item.name} fill={item.color} />)}
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  </div>
}

function RequestVolumeTrendChart({ rows }: { rows: Array<{ day: string; calls: number }> }) {
  if (!rows.length) return <EmptyState title="暂无调用趋势" detail="当前范围暂无请求记录。" />
  return <div className="request-health-chart finops-chart-surface">
    <ResponsiveContainer width="100%" height="100%">
      <ComposedChart data={rows} margin={{ left: 0, right: 8, top: 12, bottom: 0 }}>
        <CartesianGrid vertical={false} stroke="var(--border)" />
        <XAxis dataKey="day" tickLine={false} axisLine={false} tickMargin={8} interval="preserveStartEnd" />
        <YAxis tickLine={false} axisLine={false} tickMargin={8} width={40} allowDecimals={false} tickFormatter={(value) => compact.format(Number(value))} />
        <Tooltip cursor={false} content={<FinOpsChartTooltip nameFormatter={() => "调用次数"} valueFormatter={(value) => `${Number(value).toLocaleString(getIntlLocale())} 次`} />} />
        <Line dataKey="calls" type="linear" stroke="var(--chart-1)" strokeWidth={2} dot={false} activeDot={{ r: 4 }} isAnimationActive={false} />
      </ComposedChart>
    </ResponsiveContainer>
  </div>
}

/* Per-band colour, the same way the status chart beside it colours its outcomes, and for
   the same reason: one flat fill made the four bands look like four readings of one thing.

   What the colour encodes is the threshold, not the order -- the axis already spells the
   order out, so repeating it would add nothing, while "which of these is a problem" is a
   judgement the labels do not carry. This panel's own meta counts `≥ 2 s` as slow and the
   product ships an anomaly rule at the same line, so 2 s is where brand gives way to
   warning. The two bands under it differ by intensity rather than hue because they are
   both inside target; the tint is derived from --chart-1 exactly as the activity heatmap
   derives its levels, since the palette no longer holds a lighter blue as a token.

   That mix must go to `transparent`, never to `var(--background)`: oklch interpolates hue,
   the background is achromatic and records hue 0, so mixing blue toward it travels through
   purple and lands on #b9a2de. Measured, not guessed -- it reads as a fifth unrelated
   series rather than as a lighter blue.

   75% is the lightest step that still clears 3:1 against the card in BOTH themes
   (#5995d9, 3.12 light / 4.54 dark) while staying ΔE 20.5 away from the full brand blue.
   55% looked right and measured 2.24, i.e. below the floor the rest of the palette holds
   to. Anything above 80% buys contrast by collapsing the gap to the neighbouring bar. */
function RequestLatencyChart({ totals, percentage = false }: { totals: ExecutiveTotals | undefined; percentage?: boolean }) {
  const counts = [
    { name: "< 1 秒", value: totals?.latency_under_1s ?? 0, color: "var(--chart-1)" },
    { name: "1–2 秒", value: totals?.latency_1_to_2s ?? 0, color: "color-mix(in oklch, var(--chart-1) 75%, transparent)" },
    { name: "2–5 秒", value: totals?.latency_2_to_5s ?? 0, color: "var(--warning)" },
    { name: "≥ 5 秒", value: totals?.latency_over_5s ?? 0, color: "var(--destructive)" },
  ]
  const total = counts.reduce((sum, item) => sum + item.value, 0)
  const data = percentage
    ? counts.map((item) => ({ ...item, value: total ? item.value / total * 100 : 0 }))
    : counts
  return <div className="request-health-chart finops-chart-surface">
    <ResponsiveContainer width="100%" height="100%">
      <BarChart data={data} margin={{ left: 0, right: 8, top: 12, bottom: 0 }}>
        <CartesianGrid vertical={false} stroke="var(--border)" />
        <XAxis dataKey="name" tickLine={false} axisLine={false} tickMargin={8} />
        <YAxis tickLine={false} axisLine={false} tickMargin={8} width={40} allowDecimals={!percentage} domain={percentage ? [0, 100] : undefined} tickFormatter={percentage ? (value) => `${Number(value)}%` : undefined} />
        <Tooltip cursor={false} content={<FinOpsChartTooltip nameFormatter={() => percentage ? "请求占比" : "请求数"} valueFormatter={(value) => percentage ? `${decimal.format(Number(value))}%` : `${Number(value).toLocaleString(getIntlLocale())} 次`} />} />
        <Bar dataKey="value" radius={[3, 3, 0, 0]} maxBarSize={56} isAnimationActive={false}>
          {data.map((item) => <Cell key={item.name} fill={item.color} />)}
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  </div>
}

type DistributionRankingItem = { id: string; name: string; total_tokens: number; cache_read_tokens?: number; total_requests: number; estimated_cost: number; share_percent: number }

// Same-named records (two deployments of one model name) stay apart; unattributed rows keep their names.
function distributionKey(item: Pick<DistributionRankingItem, "id" | "name">) {
  return item.id && item.id !== "unattributed" ? item.id : item.name
}

// Same-named models on different connections are told apart by their connection name.
function withConnectionNames<Item extends Pick<DistributionRankingItem, "id" | "name">>(
  items: Item[], models: readonly ManagedModel[] = [],
): Item[] {
  const connections = new Map(models.map((model) => [model.id, model.runtime_name]))
  const counts = new Map<string, number>()
  for (const item of items) counts.set(item.name, (counts.get(item.name) ?? 0) + 1)
  return items.map((item) => {
    const connection = (counts.get(item.name) ?? 0) > 1 ? connections.get(item.id) : undefined
    return connection ? { ...item, name: `${item.name} · ${connection}` } : item
  })
}

function tokenRankingTooltip(value: string | number, payload?: unknown) {
  const row = payload as DistributionRankingItem | undefined
  const total = Number(value).toLocaleString(getIntlLocale())
  const cacheRead = Number(row?.cache_read_tokens ?? 0).toLocaleString(getIntlLocale())
  return `${total} tokens，其中缓存读取 ${cacheRead} tokens`
}

function DistributionRankingPanel({ title, meta, items, costAvailable, metricMode = "tokens", color, className, emptyTitle, emptyDetail }: {
  title: string
  meta: string
  items: DistributionRankingItem[]
  costAvailable: boolean
  metricMode?: "auto" | "tokens" | "requests"
  color?: string
  className?: string
  emptyTitle: string
  emptyDetail: string
}) {
  const [limit, setLimit] = useState<RankingLimit>(5)
  return <section className={`finops-panel${className ? ` ${className}` : ""}`}>
    <PanelTitle title={title} meta={meta} action={<RankingLimitSelect value={limit} onChange={setLimit} label={title} />} />
    {items.length ? <DistributionBars items={items} costAvailable={costAvailable} metricMode={metricMode} color={color} limit={limit} /> : <EmptyState title={emptyTitle} detail={emptyDetail} />}
  </section>
}

function ModelMixPanel({ title, meta, className, rows, series, metric, emptyTitle, emptyDetail }: {
  title: string
  meta: string
  className?: string
  rows: ModelMixRow[]
  series: ModelSeries[]
  metric: ModelMixMetric
  emptyTitle: string
  emptyDetail: string
}) {
  const [limit, setLimit] = useState<RankingLimit>(5)
  return <section className={`finops-panel${className ? ` ${className}` : ""}`}>
    <PanelTitle title={title} meta={meta} action={rows.length ? <RankingLimitSelect value={limit} onChange={setLimit} label={title} /> : undefined} />
    {rows.length ? <ModelMixChart rows={rows.slice(0, limit)} series={series} metric={metric} /> : <EmptyState title={emptyTitle} detail={emptyDetail} />}
  </section>
}

function MetricRankingPanel({ title, meta, className, rows, valueLabel, valueFormatter, color, domain, sortAscending, emptyTitle, emptyDetail }: {
  title: string
  meta: string
  className?: string
  rows: Array<{ name: string; value: number }>
  valueLabel: string
  valueFormatter: (value: number) => string
  color: string
  domain?: [number, number]
  sortAscending?: boolean
  emptyTitle?: string
  emptyDetail?: string
}) {
  const [limit, setLimit] = useState<RankingLimit>(5)
  const showEmpty = rows.length === 0 && emptyTitle !== undefined
  return <section className={`finops-panel${className ? ` ${className}` : ""}`}>
    <PanelTitle title={title} meta={meta} action={showEmpty ? undefined : <RankingLimitSelect value={limit} onChange={setLimit} label={title} />} />
    {showEmpty
      ? <EmptyState title={emptyTitle} detail={emptyDetail ?? ""} />
      : <HorizontalMetricChart rows={rows} limit={limit} valueLabel={valueLabel} valueFormatter={valueFormatter} color={color} domain={domain} sortAscending={sortAscending} />}
  </section>
}

function DistributionBars({ items, costAvailable, metricMode = "auto", color, limit = 5 }: { items: DistributionRankingItem[]; costAvailable: boolean; metricMode?: "auto" | "tokens" | "requests"; color?: string; limit?: RankingLimit }) {
  const grouped = new Map<string, { id: string; name: string; total_tokens: number; cache_read_tokens: number; total_requests: number; estimated_cost: number; share_percent: number }>()
  for (const item of items) {
    const key = distributionKey(item)
    const current = grouped.get(key) ?? { ...item, id: key, total_tokens: 0, cache_read_tokens: 0, total_requests: 0, estimated_cost: 0, share_percent: 0 }
    current.total_tokens += item.total_tokens
    current.cache_read_tokens += item.cache_read_tokens ?? 0
    current.total_requests += item.total_requests
    current.estimated_cost += item.estimated_cost
    current.share_percent += item.share_percent
    grouped.set(key, current)
  }
  const merged = [...grouped.values()]
  const useRequests = metricMode === "requests"
  const useCost = metricMode === "auto" && costAvailable && merged.some((item) => item.estimated_cost > 0)
  const metric = useRequests ? "total_requests" : useCost ? "estimated_cost" : "total_tokens"
  const rows = merged.sort((left, right) => right[metric] - left[metric]).slice(0, limit)
  const [chartRef, chartWidth] = useChartWidthKey()
  const labelWidth = categoryAxisWidth(rows.map((item) => item.name), chartWidth)
  return <div ref={chartRef} className="distribution-chart finops-chart-surface" style={{ minHeight: Math.max(260, rows.length * 34 + 48) }}>
    <ResponsiveContainer key={chartWidth} width="100%" height="100%">
      <BarChart data={rows} layout="vertical" barCategoryGap="22%" margin={{ left: 0, right: 16, top: 4, bottom: 0 }}>
        <CartesianGrid horizontal={false} stroke="var(--border)" />
        <XAxis type="number" height={30} tickLine={false} axisLine={false} tickMargin={8} allowDecimals={!useRequests} tickFormatter={(value) => useCost ? currency.format(Number(value)) : compact.format(Number(value))} />
        <YAxis type="category" dataKey="name" interval={0} tick={<CategoryAxisTick maxWidth={labelWidth - categoryTickGutter} />} tickLine={false} axisLine={false} tickMargin={8} width={labelWidth} />
        <Tooltip
          cursor={false}
          content={<FinOpsChartTooltip
            localizeLabel={false}
            nameFormatter={() => useRequests ? "调用次数" : useCost ? "费用" : "Token"}
            valueFormatter={(value, _name, payload) => useRequests
              ? `${Number(value).toLocaleString(getIntlLocale())} 次`
              : useCost
                ? currency.format(Number(value))
                : tokenRankingTooltip(value, payload)}
          />}
        />
        <Bar dataKey={metric} fill={color ?? (useRequests ? "var(--chart-2)" : "var(--chart-1)")} radius={[0, 3, 3, 0]} isAnimationActive={false} maxBarSize={26} />
      </BarChart>
    </ResponsiveContainer>
  </div>
}

type ModelMixMetric = "tokens" | "requests"
type ModelSeries = { key: string; label: string; color: string }
type ModelMixRow = { id: string; name: string; total: number; [key: string]: string | number }

/* The four helpers below read the server's ranking instead of raw rows, so every figure
   covers the whole window rather than the most recent 200 requests. `DistributionItem`
   carries the window metrics, and `breakdown` carries the second dimension when the caller
   asked for one, so a stacked chart no longer has to be assembled in the browser. */
function modelSeriesFromDistribution(items: DistributionItem[]): ModelSeries[] {
  return items.map((item, index) => ({
    key: `model_${index}`,
    label: item.name,
    color: `var(--chart-${index % 5 + 1})`,
  }))
}

function modelMixFromDistribution(
  items: DistributionItem[],
  metric: ModelMixMetric,
  series: ModelSeries[],
): ModelMixRow[] {
  const keyByLabel = new Map(series.map((item) => [item.label, item.key]))
  return items
    .map((item) => {
      const row: ModelMixRow = { id: item.id, name: item.name, total: 0 }
      for (const child of item.breakdown) {
        const key = keyByLabel.get(child.name)
        if (!key) continue
        const value = metric === "tokens" ? child.total_tokens : child.total_requests
        row[key] = Number(row[key] ?? 0) + value
        row.total += value
      }
      return row
    })
    .sort((left, right) => right.total - left.total)
}

function statsFromDistribution(items: DistributionItem[]): ModelStat[] {
  return items.map((item) => ({
    name: item.name,
    calls: item.total_requests,
    totalTokens: item.total_tokens,
    averageLatencyMs: item.average_latency_ms,
    successRate: item.total_requests ? item.success_requests / item.total_requests * 100 : 0,
  }))
}

function summarizeDistribution(items: DistributionItem[], metric: ModelMixMetric) {
  const value = (item: DistributionItem) =>
    metric === "tokens" ? item.total_tokens : item.total_requests
  const total = items.reduce((sum, item) => sum + value(item), 0)
  const dominant = [...items].sort((left, right) => value(right) - value(left))[0]
  if (!dominant || total === 0) return "暂无模型用量"
  const unit = metric === "tokens" ? "Token" : "调用"
  return <>主导模型 <span data-no-localize title={dominant.name}>{dominant.name}</span> · {(value(dominant) / total * 100).toFixed(1)}% {unit}</>
}

function ModelMixChart({ rows, series, metric }: { rows: ModelMixRow[]; series: ModelSeries[]; metric: ModelMixMetric }) {
  const [chartRef, chartWidth] = useChartWidthKey()
  const { hiddenSeries, toggleSeries } = useSeriesToggle()
  const visibleSeries = series.filter((item) => !hiddenSeries.includes(item.key))
  const labelWidth = categoryAxisWidth(rows.map((item) => item.name), chartWidth)
  return <div ref={chartRef} className="model-mix-chart finops-chart-surface" style={{ minHeight: Math.max(260, rows.length * 34 + 82) }}>
    <ChartSeriesLegend className="model-mix-legend" items={series} hiddenSeries={hiddenSeries} onToggle={toggleSeries} localizeLabels={false} />
    <div className="model-mix-canvas">
      <ResponsiveContainer key={chartWidth} width="100%" height="100%">
        <BarChart data={rows} layout="vertical" barCategoryGap="22%" margin={{ left: 0, right: 16, top: 4, bottom: 0 }}>
          <CartesianGrid horizontal={false} stroke="var(--border)" />
          <XAxis type="number" tickLine={false} axisLine={false} tickMargin={8} allowDecimals={metric === "tokens"} tickFormatter={(value) => metric === "tokens" ? compact.format(Number(value)) : String(value)} />
          <YAxis type="category" dataKey="name" interval={0} tick={<CategoryAxisTick maxWidth={labelWidth - categoryTickGutter} />} tickLine={false} axisLine={false} tickMargin={8} width={labelWidth} />
          <Tooltip cursor={false} content={<FinOpsChartTooltip localizeLabel={false} localizeNames={false} valueFormatter={(value) => metric === "tokens" ? `${Number(value).toLocaleString(getIntlLocale())} tokens` : `${Number(value).toLocaleString(getIntlLocale())} 次`} />} />
          {visibleSeries.map((item, index) => <Bar key={item.key} dataKey={item.key} name={item.label} stackId="models" fill={item.color} radius={index === visibleSeries.length - 1 ? [0, 3, 3, 0] : 0} isAnimationActive={false} maxBarSize={26} />)}
        </BarChart>
      </ResponsiveContainer>
    </div>
  </div>
}

/* The cross-tab dimension is a control, not a page.
 *
 * These three used to be three hardcoded panels spread across two nav items, chosen for
 * you by whatever the toolbar happened to be scoped to -- so a page titled "departments
 * and projects" showed agents and people once you drilled into a project, and four of its
 * five panels were identical to the neighbouring page. They are one chart with a
 * different grouping key, so the key belongs in the reader's hands.
 *
 * Every label is a complete literal rather than a phrase built from `label`, because the
 * locale provider walks text nodes and can only translate a sentence it can see whole. */
const mixDimensions = [
  {
    id: "department" as const, label: "部门", unit: "个部门",
    rankingTitle: "部门 Token 排行", mixTitle: "部门模型分布",
    heading: "部门 × 模型使用结构",
    emptyTitle: "暂无部门数据", mixEmptyTitle: "暂无部门模型数据",
  },
  {
    id: "agent" as const, label: "智能体", unit: "个智能体",
    rankingTitle: "智能体 Token 排行", mixTitle: "智能体模型分布",
    heading: "智能体 × 模型使用结构",
    emptyTitle: "暂无智能体数据", mixEmptyTitle: "暂无智能体模型数据",
  },
  {
    id: "user" as const, label: "人员", unit: "人",
    rankingTitle: "人员 Token 排行", mixTitle: "人员模型分布",
    heading: "人员 × 模型使用结构",
    emptyTitle: "暂无人员数据", mixEmptyTitle: "暂无人员模型数据",
  },
]

type MixDimension = (typeof mixDimensions)[number]["id"]

function ModelUsage({ filters, costAvailable }: { filters: UsageFilters; costAvailable: boolean }) {
  const [modelMetric, setModelMetric] = useState<ModelMixMetric>("tokens")
  const [dimension, setDimension] = useState<MixDimension>("department")
  const current = mixDimensions.find((item) => item.id === dimension) ?? mixDimensions[0]
  // One split query feeds both the ranking and the stacked chart, so changing the
  // dimension costs a single request and nothing the second time.
  const grouped = useQuery(finopsQueries.distribution(filters, dimension, "model"))
  const models = useQuery(finopsQueries.distribution(filters, "model"))
  const registry = useQuery(finopsQueries.registry())
  const overview = useQuery(finopsQueries.executiveOverview(filters))
  if (grouped.isLoading || models.isLoading || overview.isLoading) return <LoadingState />
  if (grouped.error || models.error || overview.error) return <ErrorState error={grouped.error ?? models.error ?? overview.error} />
  const totals = overview.data?.totals
  const modelSeries = modelSeriesFromDistribution(models.data?.items ?? [])
  const mixRows = modelMixFromDistribution(grouped.data?.items ?? [], modelMetric, modelSeries)
  const modelStats = statsFromDistribution(models.data?.items ?? [])
  const modelSummary = summarizeDistribution(models.data?.items ?? [], modelMetric)
  const totalTokens = totals?.total_tokens ?? 0
  const totalRequests = totals?.total_requests ?? 0
  const averageLatency = totals?.average_latency_ms ?? 0
  const successRate = totalRequests ? (totals?.success_requests ?? 0) / totalRequests * 100 : 0
  return <div className="finops-grid">
    {/* The KPIs describe the whole window rather than the selected dimension, so
        switching that dimension does not silently change what the numbers above the
        fold mean. */}
    <section className="finops-kpis span-3 analytics-kpis">
      <Kpi label="使用模型" value={String(modelSeries.length)} change={null} note="有调用记录" icon={Zap} />
      <Kpi label="Token 总量" value={compact.format(totalTokens)} change={null} note="当前筛选范围" icon={Bot} />
      <Kpi label="调用次数" value={compact.format(totalRequests)} change={null} note={`成功率 ${successRate.toFixed(1)}%`} icon={Activity} />
      <Kpi label="平均 Token / 次" value={totalRequests ? compact.format(totalTokens / totalRequests) : "0"} change={null} note={`${compact.format(totalTokens)} Token`} icon={Workflow} />
      <Kpi label="P95 延迟" value={formatLatency(totals?.p95_latency_ms ?? 0)} change={null} note={`平均 ${formatLatency(averageLatency)}`} icon={Clock3} />
    </section>
    {/* Models take the wide column because they are the one axis every other panel here
        shares -- the cross-tab and both quality charts are model-keyed -- so this column
        stays put while the one beside it changes with the dimension switch. */}
    <DistributionRankingPanel className="span-2" title="模型 Token 排行" meta={`${new Set(models.data?.items.map(distributionKey) ?? []).size} 个模型`} items={withConnectionNames(models.data?.items ?? [], registry.data?.models)} costAvailable={costAvailable} emptyTitle="暂无模型数据" emptyDetail="当前筛选范围暂无用量数据。" />
    <DistributionRankingPanel title={current.rankingTitle} meta={`${grouped.data?.items.length ?? 0} ${current.unit}`} items={grouped.data?.items ?? []} costAvailable={costAvailable} emptyTitle={current.emptyTitle} emptyDetail="当前筛选范围暂无用量数据。" />
    <div className="model-mix-heading span-3">
      <div><h2>{current.heading}</h2><span>{modelSummary}</span></div>
      <div className="model-mix-controls">
        <div className="usage-metric-segment" aria-label="交叉维度">
          {mixDimensions.map((item) => <button
            key={item.id}
            type="button"
            className={dimension === item.id ? "active" : ""}
            aria-pressed={dimension === item.id}
            onClick={() => setDimension(item.id)}
          >{item.label}</button>)}
        </div>
        <div className="usage-metric-segment" aria-label="模型分布指标">
          <button type="button" className={modelMetric === "tokens" ? "active" : ""} onClick={() => setModelMetric("tokens")}>Token</button>
          <button type="button" className={modelMetric === "requests" ? "active" : ""} onClick={() => setModelMetric("requests")}>调用次数</button>
        </div>
      </div>
    </div>
    <ModelMixPanel className="span-2" title={current.mixTitle} meta={`${mixRows.length} ${current.unit}`} rows={mixRows} series={modelSeries} metric={modelMetric} emptyTitle={current.mixEmptyTitle} emptyDetail="当前筛选范围暂无用量数据。" />
    <div className="analytics-quality-stack">
      <MetricRankingPanel title="模型平均延迟" meta={`整体 ${formatLatency(averageLatency)}`} rows={modelStats.map((item) => ({ name: item.name, value: item.averageLatencyMs }))} valueLabel="平均延迟" valueFormatter={(value) => formatLatency(value)} color="var(--chart-2)" />
      <MetricRankingPanel title="模型成功率" meta={`整体 ${successRate.toFixed(1)}%`} rows={modelStats.map((item) => ({ name: item.name, value: item.successRate }))} valueLabel="成功率" valueFormatter={(value) => `${value.toFixed(1)}%`} color="var(--success)" domain={[0, 100]} />
    </div>
  </div>
}

type ModelStat = { name: string; calls: number; totalTokens: number; averageLatencyMs: number; successRate: number }

function HorizontalMetricChart({ rows, limit = 5, valueLabel, valueFormatter, color, domain, sortAscending = false }: {
  rows: Array<{ name: string; value: number }>
  limit?: RankingLimit
  valueLabel: string
  valueFormatter: (value: number) => string
  color: string
  domain?: [number, number]
  sortAscending?: boolean
}) {
  const sortedRows = [...rows].sort((left, right) => sortAscending ? left.value - right.value : right.value - left.value).slice(0, limit)
  const [chartRef, chartWidth] = useChartWidthKey()
  const labelWidth = categoryAxisWidth(sortedRows.map((item) => item.name), chartWidth)
  return <div ref={chartRef} className="model-quality-chart finops-chart-surface" style={{ minHeight: Math.max(174, sortedRows.length * 30 + 56) }}>
    <ResponsiveContainer key={chartWidth} width="100%" height="100%">
      <BarChart data={sortedRows} layout="vertical" barCategoryGap="22%" margin={{ left: 0, right: 12, top: 4, bottom: 0 }}>
        <CartesianGrid horizontal={false} stroke="var(--border)" />
        <XAxis type="number" domain={domain} tickLine={false} axisLine={false} tickMargin={8} tickFormatter={(value) => valueFormatter(Number(value))} />
        <YAxis type="category" dataKey="name" interval={0} tick={<CategoryAxisTick maxWidth={labelWidth - categoryTickGutter} />} tickLine={false} axisLine={false} tickMargin={8} width={labelWidth} />
        <Tooltip cursor={false} content={<FinOpsChartTooltip localizeLabel={false} nameFormatter={() => valueLabel} valueFormatter={(value) => valueFormatter(Number(value))} />} />
        <Bar dataKey="value" fill={color} radius={[0, 3, 3, 0]} isAnimationActive={false} maxBarSize={20} />
      </BarChart>
    </ResponsiveContainer>
  </div>
}

type TrendInterval = "hour" | "day" | "week"
type TrendPoint = TrendApiResponse["points"][number]
type TrendContribution = { name: string; value: number; share: number }
type RequestQualityPoint = { day: string; calls: number; p95Latency: number }
type GovernanceRiskPoint = { day: string; errorRate: number; p95Latency: number }

const trendDimensionLabels: Record<TrendDimension, string> = {
  none: "全部",
  organization: "组织",
  department: "部门",
  project: "项目",
  agent: "智能体",
  model: "模型",
  user: "用户",
  runtime: "运行时",
  workflow: "工作流",
  team: "团队",
}

const trendMetricLabels: Record<TrendMetric, string> = {
  total_tokens: "Token",
  calls: "调用次数",
  et: "ET",
}

const trendIntervalLabels: Record<TrendInterval, string> = {
  hour: "小时",
  day: "每日",
  week: "每周",
}

function UsageTrends({ filters }: { filters: UsageFilters }) {
  const [metric, setMetric] = useState<TrendMetric>("total_tokens")
  const [interval, setInterval] = useState<TrendInterval>("hour")
  const [contributionLimit, setContributionLimit] = useState<RankingLimit>(5)
  const { hiddenSeries: hiddenTrendSeries, toggleSeries: toggleTrendSeries } = useSeriesToggle()
  const dimension = trendDimensionForFilters(filters)
  const query = useQuery(finopsQueries.trends(filters, dimension, interval))
  // Success rate, tail latency and the quality chart describe the whole window, so they read
  // server aggregates. `none` collapses each bucket to one point because a percentile cannot
  // be merged across the comparison series the main chart is grouped by.
  const overview = useQuery(finopsQueries.executiveOverview(filters))
  const qualityBuckets = useQuery(finopsQueries.trends(filters, "none", interval))
  if (query.isLoading || overview.isLoading || qualityBuckets.isLoading) return <LoadingState />
  if (query.error || overview.error || qualityBuckets.error) return <ErrorState error={query.error ?? overview.error ?? qualityBuckets.error} />

  const points = query.data?.points ?? []
  if (!points.length) return <section className="finops-panel"><PanelTitle title="用量趋势" /><EmptyState title="暂无趋势数据" detail="当前范围暂无用量数据。" /></section>

  const totals = overview.data?.totals
  const contributions = summarizeTrendContributions(points, metric)
  const leadingSeries = contributions.slice(0, 5).map((item) => item.name)
  const series = contributions.length > leadingSeries.length ? [...leadingSeries, "其他"] : leadingSeries
  const visibleTrendSeries = series
    .map((key, index) => ({ key, color: trendSeriesColor(key, index) }))
    .filter((entry) => !hiddenTrendSeries.includes(entry.key))
  const data = pivotPoints(points, metric, interval, new Set(leadingSeries))
  const buckets = summarizeTrendBuckets(points, metric)
  const peak = buckets.reduce((current, item) => item.value > current.value ? item : current, buckets[0])
  const total = contributions.reduce((sum, item) => sum + item.value, 0)
  const topContributor = contributions[0]
  const divisor = metric === "calls" ? buckets.length : (totals?.total_requests ?? 0)
  const average = divisor ? total / divisor : 0
  const successRate = totals?.total_requests
    ? totals.success_requests / totals.total_requests * 100
    : 0
  const p95Latency = totals?.p95_latency_ms ?? 0
  const qualityData: RequestQualityPoint[] = (qualityBuckets.data?.points ?? []).map((point) => ({
    day: formatTrendBucket(point.bucket_start, interval),
    calls: point.totals.calls,
    p95Latency: point.totals.p95_latency_ms,
  }))
  const averageLabel = metric === "calls" ? "平均调用 / 时段" : metric === "total_tokens" ? "平均 Token / 次" : "平均 ET / 次"
  return <div className="finops-grid trends-dashboard">
    <div className="trend-toolbar span-3" aria-label="趋势视图控制">
      <span className="trend-toolbar-label">趋势视图</span>
      <div className="trend-toolbar-controls">
        <div className="trend-control-group">
          <span>指标</span>
          <div className="trend-segment" role="group" aria-label="趋势指标">
            {(["total_tokens", "calls", "et"] as TrendMetric[]).map((value) => <button key={value} type="button" className={metric === value ? "active" : ""} aria-pressed={metric === value} onClick={() => setMetric(value)}>{trendMetricLabels[value]}</button>)}
          </div>
        </div>
        <div className="trend-control-group">
          <span>粒度</span>
          <div className="trend-segment" role="group" aria-label="趋势粒度">
            {(["hour", "day", "week"] as TrendInterval[]).map((value) => <button key={value} type="button" className={interval === value ? "active" : ""} aria-pressed={interval === value} onClick={() => setInterval(value)}>{trendIntervalLabels[value]}</button>)}
          </div>
        </div>
      </div>
    </div>
    <section className="finops-kpis span-3 trends-kpis">
      <Kpi label={`总${trendMetricLabels[metric]}`} value={formatTrendMetric(metric, total)} change={null} note={`${(totals?.total_requests ?? 0).toLocaleString(getIntlLocale())} 次调用`} icon={Activity} />
      <Kpi label={averageLabel} value={formatTrendMetric(metric, average)} change={null} note={metric === "calls" ? `${buckets.length} 个活跃时段` : "当前筛选范围"} icon={Zap} />
      <Kpi label="峰值时段" value={formatTrendBucket(peak.bucket, interval)} change={null} note={formatTrendMetric(metric, peak.value)} icon={Clock3} />
      <Kpi label={`主要${trendDimensionLabels[dimension]}`} value={topContributor.name} change={null} note={`${decimal.format(topContributor.share)}% 用量占比`} icon={Workflow} localizeValue={dimension === "none"} />
      <Kpi label="请求成功率" value={`${decimal.format(successRate)}%`} change={null} note={`P95 ${formatLatency(p95Latency)}`} icon={ShieldAlert} />
    </section>
    <section className="finops-panel span-3 trend-main-panel">
      <PanelTitle title="用量趋势" meta={`按${trendDimensionLabels[dimension]}对比`} />
      <ChartSeriesLegend
        className="trend-series-legend"
        items={series.map((key, index) => ({ key, label: key, color: trendSeriesColor(key, index), localize: key === "其他" }))}
        hiddenSeries={hiddenTrendSeries}
        onToggle={toggleTrendSeries}
        localizeLabels={dimension === "none"}
      />
      <div className="trend-main-chart finops-chart-surface">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={data} margin={{ left: 0, right: 8, top: 8, bottom: 0 }}>
            <CartesianGrid vertical={false} stroke="var(--border)" />
            <XAxis dataKey="day" axisLine={false} tickLine={false} tickMargin={8} interval="preserveStartEnd" />
            <YAxis axisLine={false} tickLine={false} tickMargin={8} width={56} tickFormatter={(value) => compact.format(Number(value))} />
            <Tooltip cursor={false} content={<FinOpsChartTooltip localizeNames={dimension === "none" ? true : name => name === "其他"} valueFormatter={(value) => formatTrendMetric(metric, Number(value), true)} />} />
            {visibleTrendSeries.map((entry, index) => <Bar key={entry.key} dataKey={entry.key} stackId="usage" fill={entry.color} isAnimationActive={false} maxBarSize={54} radius={index === visibleTrendSeries.length - 1 ? [3, 3, 0, 0] : 0} />)}
          </BarChart>
        </ResponsiveContainer>
      </div>
    </section>
    <section className="finops-panel trend-contribution-panel">
      <PanelTitle title={`${trendDimensionLabels[dimension]}贡献排行`} meta={`${contributions.length} 项`} action={<RankingLimitSelect value={contributionLimit} onChange={setContributionLimit} label={`${trendDimensionLabels[dimension]}贡献排行`} />} />
      <TrendContributionChart rows={contributions} metric={metric} limit={contributionLimit} />
    </section>
    <section className="finops-panel span-2 trend-quality-panel">
      <PanelTitle title="请求质量趋势" meta={`整体成功率 ${decimal.format(successRate)}%`} />
      {qualityData.length ? <RequestQualityTrendChart rows={qualityData} /> : <EmptyState title="暂无请求质量数据" detail="当前范围暂无请求记录。" />}
    </section>
  </div>
}

function summarizeTrendContributions(points: TrendPoint[], metric: TrendMetric): TrendContribution[] {
  const totals = new Map<string, number>()
  for (const point of points) totals.set(point.label, (totals.get(point.label) ?? 0) + point.totals[metric])
  const total = [...totals.values()].reduce((sum, value) => sum + value, 0)
  return [...totals.entries()]
    .map(([name, value]) => ({ name, value, share: total ? value / total * 100 : 0 }))
    .sort((left, right) => right.value - left.value)
}

function summarizeTrendBuckets(points: TrendPoint[], metric: TrendMetric) {
  const totals = new Map<string, number>()
  for (const point of points) totals.set(point.bucket_start, (totals.get(point.bucket_start) ?? 0) + point.totals[metric])
  return [...totals.entries()].map(([bucket, value]) => ({ bucket, value })).sort((left, right) => left.bucket.localeCompare(right.bucket))
}

function pivotPoints(points: TrendPoint[], metric: TrendMetric, interval: TrendInterval, leadingSeries: Set<string>) {
  const rows = new Map<string, Record<string, string | number>>()
  for (const point of points) {
    const key = leadingSeries.has(point.label) ? point.label : "其他"
    const row = rows.get(point.bucket_start) ?? { day: formatTrendBucket(point.bucket_start, interval) }
    row[key] = Number(row[key] ?? 0) + point.totals[metric]
    rows.set(point.bucket_start, row)
  }
  return [...rows.values()]
}

function formatTrendMetric(metric: TrendMetric, value: number, withUnit = false) {
  if (metric === "et") return decimal.format(value)
  if (metric === "calls") return withUnit ? `${Math.round(value).toLocaleString(getIntlLocale())} 次` : compact.format(value)
  return withUnit ? `${Math.round(value).toLocaleString(getIntlLocale())} tokens` : compact.format(value)
}

function formatTrendBucket(timestamp: string, interval: TrendInterval) {
  const date = new Date(timestamp)
  const locale = getIntlLocale()
  if (interval === "hour") return date.toLocaleString(locale, {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    ...(locale === "en-US" ? { minute: "2-digit" as const } : {}),
    hour12: false,
    timeZone: "UTC",
  })
  return date.toLocaleDateString(getIntlLocale(), { month: "2-digit", day: "2-digit", timeZone: "UTC" })
}

function trendSeriesColor(key: string, index: number) {
  return key === "其他" ? "var(--muted-foreground)" : `var(--chart-${(index % 5) + 1})`
}

function TrendContributionChart({ rows, metric, limit }: { rows: TrendContribution[]; metric: TrendMetric; limit: RankingLimit }) {
  const data = rows.slice(0, limit)
  const [chartRef, chartWidth] = useChartWidthKey()
  const labelWidth = categoryAxisWidth(data.map((item) => item.name), chartWidth)
  return <div ref={chartRef} className="trend-contribution-chart finops-chart-surface" style={{ minHeight: Math.max(280, data.length * 32 + 56) }}>
    <ResponsiveContainer key={chartWidth} width="100%" height="100%">
      <BarChart data={data} layout="vertical" barCategoryGap="22%" margin={{ left: 0, right: 12, top: 8, bottom: 0 }}>
        <CartesianGrid horizontal={false} stroke="var(--border)" />
        <XAxis type="number" axisLine={false} tickLine={false} tickMargin={8} tickFormatter={(value) => compact.format(Number(value))} />
        <YAxis type="category" dataKey="name" interval={0} tick={<CategoryAxisTick maxWidth={labelWidth - categoryTickGutter} />} axisLine={false} tickLine={false} tickMargin={8} width={labelWidth} />
        <Tooltip cursor={false} content={<FinOpsChartTooltip localizeLabel={false} nameFormatter={() => trendMetricLabels[metric]} valueFormatter={(value) => formatTrendMetric(metric, Number(value), true)} />} />
        <Bar dataKey="value" fill="var(--chart-1)" radius={[0, 3, 3, 0]} maxBarSize={22} isAnimationActive={false} />
      </BarChart>
    </ResponsiveContainer>
  </div>
}

function RequestQualityTrendChart({ rows }: { rows: RequestQualityPoint[] }) {
  const { hiddenSeries, toggleSeries, isHidden } = useSeriesToggle()
  const showCalls = !isHidden("calls")
  const showLatency = !isHidden("latency")
  return <div className="trend-quality-chart finops-chart-surface">
    <ChartSeriesLegend
      className="trend-quality-legend"
      items={[{ key: "calls", label: "调用次数", markClassName: "calls" }, { key: "latency", label: "P95 时延", markClassName: "latency" }]}
      hiddenSeries={hiddenSeries}
      onToggle={toggleSeries}
    />
    <div className="trend-quality-canvas">
      <ResponsiveContainer width="100%" height="100%">
        <ComposedChart data={rows} margin={{ left: 0, right: 4, top: 8, bottom: 0 }}>
          <CartesianGrid vertical={false} stroke="var(--border)" />
          <XAxis dataKey="day" axisLine={false} tickLine={false} tickMargin={8} interval="preserveStartEnd" />
          {showCalls && <YAxis yAxisId="calls" axisLine={false} tickLine={false} tickMargin={8} width={40} allowDecimals={false} />}
          {showLatency && <YAxis yAxisId="latency" orientation="right" axisLine={false} tickLine={false} tickMargin={8} width={56} tickFormatter={(value) => formatLatency(Number(value))} />}
          <Tooltip cursor={false} content={<FinOpsChartTooltip valueFormatter={(value, name) => name === "P95 时延" ? formatLatency(Number(value)) : `${Number(value).toLocaleString(getIntlLocale())} 次`} />} />
          {showCalls && <Bar yAxisId="calls" dataKey="calls" name="调用次数" fill="var(--chart-1)" radius={[3, 3, 0, 0]} maxBarSize={42} isAnimationActive={false} />}
          {/* linear, not monotone: a percentile is measured per bucket and a curve between
              two of them is invented. Same rule as the usage activity chart. */}
          {showLatency && <Line yAxisId="latency" dataKey="p95Latency" name="P95 时延" type="linear" stroke="var(--chart-2)" strokeWidth={2} dot={false} activeDot={{ r: 4 }} isAnimationActive={false} />}
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  </div>
}

function GovernanceRiskTrendChart({ rows }: { rows: GovernanceRiskPoint[] }) {
  const { hiddenSeries, toggleSeries, isHidden } = useSeriesToggle()
  const showErrors = !isHidden("errors")
  const showLatency = !isHidden("latency")
  return <div className="governance-risk-chart finops-chart-surface">
    <ChartSeriesLegend
      className="governance-chart-legend"
      items={[{ key: "errors", label: "错误率", markClassName: "errors" }, { key: "latency", label: "P95 时延", markClassName: "latency" }]}
      hiddenSeries={hiddenSeries}
      onToggle={toggleSeries}
    />
    <div className="governance-risk-canvas">
      <ResponsiveContainer width="100%" height="100%">
        <ComposedChart data={rows} margin={{ left: 0, right: 4, top: 8, bottom: 0 }}>
          <CartesianGrid vertical={false} stroke="var(--border)" />
          <XAxis dataKey="day" axisLine={false} tickLine={false} tickMargin={8} interval="preserveStartEnd" />
          {showErrors && <YAxis yAxisId="errors" axisLine={false} tickLine={false} tickMargin={8} width={44} tickFormatter={(value) => `${decimal.format(Number(value))}%`} />}
          {showLatency && <YAxis yAxisId="latency" orientation="right" axisLine={false} tickLine={false} tickMargin={8} width={56} tickFormatter={(value) => formatLatency(Number(value))} />}
          <Tooltip cursor={false} content={<FinOpsChartTooltip valueFormatter={(value, name) => name === "P95 时延" ? formatLatency(Number(value)) : `${decimal.format(Number(value))}%`} />} />
          {showErrors && <Bar yAxisId="errors" dataKey="errorRate" name="错误率" fill="var(--destructive)" radius={[3, 3, 0, 0]} maxBarSize={42} isAnimationActive={false} />}
          {showLatency && <Line yAxisId="latency" dataKey="p95Latency" name="P95 时延" type="linear" stroke="var(--chart-2)" strokeWidth={2} dot={false} activeDot={{ r: 4 }} isAnimationActive={false} />}
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  </div>
}

function Governance({ filters, entities, models, onOpenRequest }: { filters: UsageFilters; entities: EnterpriseEntityCatalog; models: ManagedModel[]; onOpenRequest: (requestId: string) => void }) {
  const rules = useQuery(finopsQueries.anomalyRules())
  // Every figure below describes the whole window, so each comes from a server aggregate:
  // totals for the KPIs and the two histograms, the model distribution for per-model success
  // and failure counts, and an ungrouped daily trend for the risk chart. The request page is
  // still fetched, but only so the signal dialog can show the actual rows behind a signal.
  const overview = useQuery(finopsQueries.executiveOverview(filters))
  const anomalies = useQuery(finopsQueries.anomalies(filters))
  const modelUsage = useQuery(finopsQueries.distribution(filters, "model"))
  const riskBuckets = useQuery(finopsQueries.trends(filters, "none", "day"))
  const requests = useQuery(finopsQueries.requests(filters))
  const [selectedSignal, setSelectedSignal] = useState<UsageAnomaly | null>(null)
  if (rules.isLoading || overview.isLoading || anomalies.isLoading || modelUsage.isLoading || riskBuckets.isLoading || requests.isLoading) return <LoadingState />
  if (rules.error || overview.error || anomalies.error || modelUsage.error || riskBuckets.error || requests.error) return <ErrorState error={rules.error ?? overview.error ?? anomalies.error ?? modelUsage.error ?? riskBuckets.error ?? requests.error} />
  const requestRows = priceRequests(requests.data ?? [], models)
  const totals = overview.data?.totals
  const signals = anomalies.data ?? []
  const modelRows = modelUsage.data?.items ?? []
  const failedRequests = totals?.failed_requests
    ?? ((totals?.client_error_requests ?? 0) + (totals?.server_error_requests ?? 0))
  const slowRequests = (totals?.latency_2_to_5s ?? 0) + (totals?.latency_over_5s ?? 0)
  const criticalSignals = signals.filter((item) => item.severity === "critical").length
  const warningSignals = signals.filter((item) => item.severity === "warning").length
  const errorRate = totals?.error_rate ?? 0
  const p95Latency = totals?.p95_latency_ms ?? 0
  const modelFailures = modelRows.map((item) => ({
    name: item.name,
    value: item.failed_requests ?? (item.client_error_requests + item.server_error_requests),
  }))
  const affectedModels = modelFailures.filter((item) => item.value > 0).length
  const modelStats = modelRows.map((item) => ({
    name: item.name,
    successRate: item.total_requests ? item.success_requests / item.total_requests * 100 : 0,
  }))
  const failureSources = modelFailures
    .filter((item) => item.value > 0)
    .sort((left, right) => right.value - left.value)
  const riskTrend: GovernanceRiskPoint[] = (riskBuckets.data?.points ?? []).map((point) => ({
    day: new Date(point.bucket_start).toLocaleDateString(getIntlLocale(), { month: "numeric", day: "numeric" }),
    errorRate: point.totals.calls ? point.totals.failed_calls / point.totals.calls * 100 : 0,
    p95Latency: point.totals.p95_latency_ms,
  }))
  return <div className="finops-grid governance-dashboard">
    <section className="finops-kpis span-3 governance-kpis">
      <Kpi label="活跃信号" value={String(signals.length)} change={null} note={`${criticalSignals} 严重 · ${warningSignals} 警告`} icon={ShieldAlert} />
      <Kpi label="严重异常" value={String(criticalSignals)} change={null} note="需要优先处理" icon={CircleAlert} />
      <Kpi label="失败请求" value={String(failedRequests)} change={null} note={`错误率 ${decimal.format(errorRate)}%`} icon={AlertTriangle} />
      <Kpi label="慢请求" value={String(slowRequests)} change={null} note="响应时间 ≥ 2 s" icon={Clock3} />
      <Kpi label="受影响模型" value={String(affectedModels)} change={null} note={`P95 ${formatLatency(p95Latency)}`} icon={Bot} />
    </section>
    <AnomalyRuleManagement rules={rules.data ?? []} entities={entities} models={models} />
    <section className="finops-panel governance-chart-panel"><PanelTitle title="请求状态" meta={`${failedRequests} 次失败`} /><RequestHealthChart totals={totals} /></section>
    <section className="finops-panel governance-chart-panel"><PanelTitle title="延迟分布" meta={`${slowRequests} 次 ≥ 2 s`} /><RequestLatencyChart totals={totals} /></section>
    <MetricRankingPanel className="governance-chart-panel" title="模型成功率" meta={`${modelStats.length} 个模型`} rows={modelStats.map((item) => ({ name: item.name, value: item.successRate }))} valueLabel="成功率" valueFormatter={(value) => `${decimal.format(value)}%`} color="var(--success)" domain={[0, 100]} />
    <section className="finops-panel span-2"><PanelTitle title="风险变化" meta="错误率 · P95 时延" />{riskTrend.length ? <GovernanceRiskTrendChart rows={riskTrend} /> : <EmptyState title="暂无风险趋势" detail="当前范围暂无请求数据。" />}</section>
    <MetricRankingPanel className="governance-chart-panel" title="失败来源" meta={`${affectedModels} 个模型`} rows={failureSources} valueLabel="失败请求" valueFormatter={(value) => `${value.toLocaleString(getIntlLocale())} 次`} color="var(--destructive)" emptyTitle="暂无失败请求" emptyDetail="当前范围未发现失败调用。" />
    <section className="finops-panel span-3 governance-signals"><PanelTitle title="触发信号明细" meta={`${signals.length} 项 · ${criticalSignals} 严重 · ${warningSignals} 警告`} /><GovernanceSignalTable signals={signals} onSelect={setSelectedSignal} /></section>
    <GovernanceSignalDialog signal={selectedSignal} rule={(rules.data ?? []).find((rule) => rule.id === selectedSignal?.rule_id)} requests={requestRows} onClose={() => setSelectedSignal(null)} onOpenRequest={onOpenRequest} />
  </div>
}

const SIGNALS_PER_PAGE = 10

/** The triggered-signal table, paged.
 *
 *  Paging is client-side because the whole list already is: `/anomalies` is capped at 100
 *  rows and the page holds all of them, so asking the server again would buy nothing and
 *  cost a round trip. This is the opposite of the request list, where the cap is the
 *  problem rather than the page size.
 */
function GovernanceSignalTable({ signals, onSelect }: {
  signals: UsageAnomaly[]
  onSelect: (signal: UsageAnomaly) => void
}) {
  const labelId = useId()
  const [page, setPage] = useState(0)
  const pageCount = Math.max(1, Math.ceil(signals.length / SIGNALS_PER_PAGE))
  // Changing a filter can shrink the list under the current page, which would otherwise
  // leave the reader on a page that no longer exists, looking at nothing.
  const current = Math.min(page, pageCount - 1)
  useEffect(() => { if (page !== current) setPage(current) }, [page, current])

  if (!signals.length) {
    return <EmptyState title="暂无异常" detail="当前筛选范围未触发治理规则。" />
  }
  const start = current * SIGNALS_PER_PAGE
  const rows = signals.slice(start, start + SIGNALS_PER_PAGE)
  return <>
    <ResizableGridTable className="governance-table" role="table" aria-label="治理信号" headerSelector=".governance-head" minWidths={[220, 120, 90, 90, 140, 24]} columnGap={14} horizontalPadding={36}>
      <div className="governance-head" role="row"><span>信号</span><span>维度</span><span>实际值</span><span>阈值</span><span>时间</span><span /></div>
      {rows.map((item) => <button type="button" className="governance-signal-row" key={item.id} aria-labelledby={`${labelId}-action-${item.id} ${labelId}-title-${item.id} ${labelId}-name-${item.id}`} onClick={() => onSelect(item)}><span><span id={`${labelId}-action-${item.id}`} className="sr-only">查看信号详情</span><i className={item.severity} /><b id={`${labelId}-title-${item.id}`} data-no-localize title={item.title}>{item.title}</b><small>{item.description}</small></span><span id={`${labelId}-name-${item.id}`}>{item.dimension === "scope" ? <span key="scope-label">{item.dimension_name}</span> : <span key="dimension-name" data-no-localize title={item.dimension_name}>{item.dimension_name}</span>}</span><span>{item.actual_value.toFixed(2)}</span><span>{item.threshold_value.toFixed(2)}</span><span>{new Date(item.detected_at).toLocaleString(getIntlLocale())}</span><ChevronRight aria-hidden="true" size={16} /></button>)}
    </ResizableGridTable>
    {pageCount > 1 && <div className="people-table-footer">
      {/* Controls on the left, count on the right: the assistant FAB is anchored to the
          bottom-right corner and was overlapping the next-page button. */}
      <div>
        <Button type="button" variant="outline" size="icon-sm" aria-label="上一页" disabled={current === 0} onClick={() => setPage(current - 1)}><ChevronLeft size={14} /></Button>
        <span>{current + 1} / {pageCount}</span>
        <Button type="button" variant="outline" size="icon-sm" aria-label="下一页" disabled={current >= pageCount - 1} onClick={() => setPage(current + 1)}><ChevronRight size={14} /></Button>
      </div>
      {/* One template literal, not JSX interpolation: the locale provider walks text
          nodes, so a sentence split across nodes can only ever be half-translated. */}
      <div><span>{`显示 ${(start + 1).toLocaleString(getIntlLocale())}–${(start + rows.length).toLocaleString(getIntlLocale())}，共 ${signals.length.toLocaleString(getIntlLocale())} 项`}</span></div>
    </div>}
  </>
}

function signalScopeRequests(rule: AnomalyRule | undefined, requests: UsageRequestSummary[]) {
  if (!rule || rule.scope_type === "global" || !rule.scope_id) return requests
  if (rule.scope_type === "organization") return requests.filter((request) => request.organization_id === rule.scope_id)
  if (rule.scope_type === "department") return requests.filter((request) => request.department_id === rule.scope_id)
  if (rule.scope_type === "project") return requests.filter((request) => request.project_id === rule.scope_id)
  if (rule.scope_type === "agent") return requests.filter((request) => request.agent_id === rule.scope_id)
  if (rule.scope_type === "model") return requests.filter((request) => request.model_id === rule.scope_id)
  return requests.filter((request) => request.user_id === rule.scope_id)
}

const signalMetricLabels: Record<AnomalyRule["metric"], string> = {
  error_rate_percent: "错误率",
  request_latency_ms: "请求延迟",
  request_cost_usd: "单次请求成本",
  agent_request_count: "智能体调用量",
}

function GovernanceSignalDialog({ signal, rule, requests, onClose, onOpenRequest }: {
  signal: UsageAnomaly | null
  rule: AnomalyRule | undefined
  requests: UsageRequestSummary[]
  onClose: () => void
  onOpenRequest: (requestId: string) => void
}) {
  const scopedRequests = signalScopeRequests(rule, requests)
  const linkedRequest = signal?.request_id ? requests.find((request) => request.request_id === signal.request_id) : undefined
  const failedRequests = scopedRequests.filter(requestTraceFailed).length
  return <Dialog open={signal != null} onOpenChange={(open) => { if (!open) onClose() }}>
    {signal && <DialogContent className="registry-editor-dialog governance-signal-dialog" finalFocus={false}>
      <div className="registry-editor">
        <DialogHeader className="registry-editor-header">
          <DialogTitle>信号详情</DialogTitle>
          <DialogDescription><span data-no-localize>{signal.title}</span></DialogDescription>
        </DialogHeader>
        <div className="registry-editor-body governance-signal-dialog-body">
          <div className="governance-signal-summary">
            <span data-severity={signal.severity}>{signal.severity === "critical" ? "严重" : signal.severity === "warning" ? "警告" : "信息"}</span>
            <div><small>实际值</small><strong>{signal.actual_value.toFixed(2)}</strong></div>
            <div><small>阈值</small><strong>{signal.threshold_value.toFixed(2)}</strong></div>
          </div>
          <dl className="governance-signal-facts">
            <div><dt>触发规则</dt><dd><span data-no-localize>{rule?.name ?? signal.title}</span></dd></div>
            <div><dt>信号类型</dt><dd>{rule ? signalMetricLabels[rule.metric] : signal.dimension}</dd></div>
            <div><dt>维度</dt><dd>{signal.dimension === "scope" ? <span key="scope-label">{signal.dimension_name}</span> : <span key="dimension-name" data-no-localize title={signal.dimension_name}>{signal.dimension_name}</span>}</dd></div>
            <div><dt>触发时间</dt><dd>{new Date(signal.detected_at).toLocaleString(getIntlLocale())}</dd></div>
            <div><dt>样本数</dt><dd>{scopedRequests.length.toLocaleString(getIntlLocale())}</dd></div>
            <div><dt>最小样本</dt><dd>{rule?.minimum_sample_size.toLocaleString(getIntlLocale()) ?? "--"}</dd></div>
          </dl>
          <section className="governance-signal-evidence">
            <h3>行为证据</h3>
            <p>{linkedRequest ? "该信号由单个请求触发，可查看完整请求链路、Token 和错误信息。" : "该信号由当前筛选范围内的聚合样本触发。"}</p>
            {linkedRequest ? <dl>
              <div><dt>请求状态</dt><dd>HTTP {linkedRequest.status_code}</dd></div>
              <div><dt>模型</dt><dd data-no-localize>{linkedRequest.model_name}</dd></div>
              <div><dt>人员</dt><dd data-no-localize>{linkedRequest.user_name}</dd></div>
              <div><dt>Token</dt><dd>{linkedRequest.total_tokens.toLocaleString(getIntlLocale())}</dd></div>
              <div><dt>请求延迟</dt><dd>{formatLatency(linkedRequest.latency_ms)}</dd></div>
              <div><dt>Request ID</dt><dd><code>{linkedRequest.request_id}</code></dd></div>
            </dl> : <dl>
              <div><dt>请求数</dt><dd>{scopedRequests.length.toLocaleString(getIntlLocale())}</dd></div>
              <div><dt>失败请求</dt><dd>{failedRequests.toLocaleString(getIntlLocale())}</dd></div>
              <div><dt>作用范围</dt><dd>{rule?.scope_type === "global" ? <span key="global-label">全部范围</span> : signal.dimension === "scope" ? <span key="scope-label">{signal.dimension_name}</span> : <span key="scope-name" data-no-localize title={signal.dimension_name}>{signal.dimension_name}</span>}</dd></div>
              <div><dt>阈值模式</dt><dd>{rule?.threshold_mode === "percentile" ? "动态百分位" : "固定阈值"}</dd></div>
            </dl>}
          </section>
        </div>
        <DialogClose render={<Button type="button" variant="ghost" size="icon-sm" className="registry-editor-close" />}><X size={16} /><span className="sr-only">关闭</span></DialogClose>
        <DialogFooter className="registry-editor-footer">
          <DialogClose render={<Button type="button" variant="outline" />}>关闭</DialogClose>
          {signal.request_id && <Button type="button" onClick={() => onOpenRequest(signal.request_id!)}><Activity size={14} />查看请求追踪</Button>}
        </DialogFooter>
      </div>
    </DialogContent>}
  </Dialog>
}

export function requestTraceId(request: UsageRequestSummary): string {
  return request.trace_id ?? request.correlation_id ?? request.request_id;
}

export function requestTraceFailed(request: UsageRequestSummary): boolean {
  return request.platform_outcome === "failed"
    || request.provider_outcome === "failed" || request.provider_outcome === "interrupted"
    || (request.gateway_status_code ?? request.status_code ?? 0) >= 400;
}

function requestTraceSucceeded(request: UsageRequestSummary): boolean {
  return !requestTraceFailed(request) && (request.provider_outcome === "completed"
    || (request.provider_outcome == null && request.status_code != null));
}

function requestTraceMatches(
  item: UsageRequestSummary,
  search: string,
  status: "all" | "success" | "error",
): boolean {
  const matchesStatus = status === "all"
    || (!item.unbound_router_observation
      && (status === "success" ? requestTraceSucceeded(item) : requestTraceFailed(item)));
  return matchesStatus && (!search || [
    item.request_id,
    item.correlation_id,
    item.trace_id,
    item.upstream_request_id,
    item.agent_name,
    item.model_name,
    item.router_name,
    item.selected_model_name,
    item.user_name,
    item.project_name,
  ].some((value) => value?.toLocaleLowerCase().includes(search)));
}

function RequestTrace({
  filters,
  models,
}: {
  filters: UsageFilters;
  models: ManagedModel[];
}) {
  const initialRequestId = new URLSearchParams(window.location.search).get("request")
  const [selected, setSelected] = useState<string | null>(initialRequestId);
  const pinnedSelection = useRef<string | null>(initialRequestId)
  const [searchText, setSearchText] = useState(initialRequestId ?? "");
  const [statusFilter, setStatusFilter] = useState<"all" | "success" | "error">("all");
  const pagesOptions = finopsQueries.requestPages(filters, "fixed")
  const queryClient = useQueryClient()
  const query = useInfiniteQuery(pagesOptions)
  const fetchedRows = query.data?.pages.flatMap((page) => page.items) ?? []
  const loadingNextPageRef = useRef(false)
  // The header describes the whole window, so it reads the server aggregate. The list below
  // is a page of recent requests and legitimately uses the rows.
  const overview = useQuery(finopsQueries.executiveOverview(filters))
  const volumeTrend = useQuery(finopsQueries.trends(filters, "none", "day"))
  const detailOptions = finopsQueries.requestDetail(selected ?? "")
  const detail = useQuery(detailOptions)
  const deadline = detail.data?.reconciliation_deadline
  const needsReadback = Boolean(
    detail.data?.router_pending || detail.data?.provider_outcome === "unknown"
    || detail.data?.usage_breakdown_available === false,
  )
  useEffect(() => {
    if (!selected || !deadline || !needsReadback) return
    const started = Date.now()
    const cutoff = Math.min(Date.parse(deadline), started + 20 * 60_000)
    let timer: ReturnType<typeof setTimeout> | undefined
    let stopped = false
    let busy = false
    const schedule = (immediate = false) => {
      clearTimeout(timer)
      if (stopped || busy || document.hidden || !navigator.onLine || Date.now() >= cutoff) return
      const delay = immediate ? 0 : Date.now() - started < 60_000 ? 10_000 : 60_000
      if (Date.now() + delay >= cutoff) return
      timer = setTimeout(async () => {
        if (stopped || document.hidden || !navigator.onLine || Date.now() >= cutoff) return
        busy = true
        try {
          const readback = await queryClient.fetchQuery(finopsQueries.requestDetailReadback(selected))
          if (stopped) return
          queryClient.setQueryData<UsageRequestDetail>(detailOptions.queryKey, (current) => {
            if (!current || requestTraceId(current) !== requestTraceId(readback)) return current
            if ((readback.evidence_updated_at ?? "") < (current.evidence_updated_at ?? "")) {
              return current
            }
            if (!current.router_pending && readback.router_pending && current.router_id) {
              return { ...readback, router_id: current.router_id, router_name: current.router_name,
                router_version: current.router_version, router_attempts: current.router_attempts,
                router_pending: false, router_preview: current.router_preview }
            }
            return readback
          })
        } catch (error) {
          const status = error instanceof Error && "status" in error ? Number(error.status) : 0
          if (status >= 400 && status < 500) stopped = true
        } finally {
          busy = false
          schedule()
        }
      }, delay)
    }
    const onResume = () => schedule(true)
    document.addEventListener("visibilitychange", onResume)
    window.addEventListener("online", onResume)
    window.addEventListener("offline", onResume)
    schedule()
    return () => {
      stopped = true
      clearTimeout(timer)
      document.removeEventListener("visibilitychange", onResume)
      window.removeEventListener("online", onResume)
      window.removeEventListener("offline", onResume)
    }
  }, [selected, deadline, needsReadback, queryClient])
  const selectedSummary = detail.data && fetchedRows.find(
    item => requestTraceId(item) === requestTraceId(detail.data!),
  )
  const newerDetail = selectedSummary && detail.data?.evidence_updated_at
    && detail.data.evidence_updated_at > (selectedSummary.evidence_updated_at ?? "")
    ? detail.data : undefined
  const [countsUpdating, setCountsUpdating] = useState(false)
  const refreshedEvidence = useRef<string>("")
  const advanceKey = newerDetail ? `${JSON.stringify(filters)}:${requestTraceId(newerDetail)}:${newerDetail.evidence_updated_at}` : ""
  useEffect(() => {
    if (!advanceKey || refreshedEvidence.current === advanceKey) return
    let cancelled = false
    refreshedEvidence.current = advanceKey
    setCountsUpdating(true)
    void queryClient.fetchQuery(finopsQueries.requestPageReadback(filters)).then(async (page) => {
      if (cancelled) return
      await queryClient.cancelQueries({ queryKey: pagesOptions.queryKey, exact: true })
      if (cancelled) return
      queryClient.setQueryData(pagesOptions.queryKey, { pages: [page], pageParams: [null] })
      setCountsUpdating(false)
    }, () => {
      if (!cancelled) setCountsUpdating(true)
    })
    return () => {
      cancelled = true
    }
  }, [advanceKey, queryClient])
  const requestRows = newerDetail
    ? fetchedRows.map(item => requestTraceId(item) === requestTraceId(newerDetail) ? newerDetail : item)
    : fetchedRows
  const normalizedSearch = searchText.trim().toLocaleLowerCase();
  const matchingRows = requestRows.filter((item) => requestTraceMatches(item, normalizedSearch, statusFilter))
  const firstMatching = matchingRows.find(item => !item.unbound_router_observation) ?? matchingRows[0]
  const firstMatchingId = firstMatching ? requestTraceId(firstMatching) : null
  const selectedMatches = matchingRows.some((item) => requestTraceId(item) === selected)
  const keepDeepLink = initialRequestId !== null && statusFilter === "all"
    && (normalizedSearch === initialRequestId.toLocaleLowerCase()
      || (requestRows.length === 0 && normalizedSearch === ""))
  useEffect(() => {
    if (!selectedMatches && !(selected !== null && pinnedSelection.current === selected)) {
      const nextSelection = keepDeepLink ? initialRequestId : firstMatchingId
      if (selected !== nextSelection) setSelected(nextSelection)
    }
  }, [firstMatchingId, initialRequestId, keepDeepLink, selected, selectedMatches])
  const loadNextPage = () => {
    if (!query.hasNextPage || query.isFetchingNextPage || loadingNextPageRef.current) return
    loadingNextPageRef.current = true
    void query.fetchNextPage().finally(() => { loadingNextPageRef.current = false })
  }
  if (query.isLoading || overview.isLoading || volumeTrend.isLoading) return <LoadingState />;
  if (query.error || overview.error || volumeTrend.error) return <ErrorState error={query.error ?? overview.error ?? volumeTrend.error} />;
  if (!requestRows.length && !selected && !initialRequestId)
    return (
      <EmptyState
        title="暂无请求记录"
        detail="调用完成后可在此按 requestId 查询。"
      />
    );
  const pricedRows = priceRequests(requestRows, models);
  const attemptsByRequest = new Map<string, UsageRequestSummary[]>();
  for (const item of pricedRows) {
    if (item.unbound_router_observation) continue;
    const attempts = attemptsByRequest.get(item.request_id) ?? [];
    attempts.push(item);
    attemptsByRequest.set(item.request_id, attempts);
  }
  const attemptPositions = new Map<string, { index: number; total: number }>();
  for (const attempts of attemptsByRequest.values()) {
    attempts.sort((left, right) => left.timestamp.localeCompare(right.timestamp));
    attempts.forEach((item, index) => {
      attemptPositions.set(requestTraceId(item), { index: index + 1, total: attempts.length });
    });
  }
  const visibleRows = pricedRows.filter((item) => requestTraceMatches(item, normalizedSearch, statusFilter));
  const logicalRows = visibleRows.filter(item => !item.unbound_router_observation);
  const unboundRows = visibleRows.filter(item => item.unbound_router_observation);
  const renderTraceRow = (item: UsageRequestSummary) => (
    <TraceRow
      key={requestTraceId(item)}
      item={item}
      active={selected === requestTraceId(item)}
      onClick={() => {
        pinnedSelection.current = requestTraceId(item)
        setSelected(pinnedSelection.current)
      }}
      costAvailable={estimateRequestCost(item, models) !== null}
      attempt={attemptPositions.get(requestTraceId(item))}
    />
  )
  const totals = overview.data?.totals;
  const counts = query.data?.pages[0]?.counts;
  const windowRequests = counts?.total_requests ?? 0;
  const clientErrors = counts?.http_4xx_requests ?? counts?.client_error_requests ?? 0;
  const serverErrors = counts?.http_5xx_requests ?? counts?.server_error_requests ?? 0;
  const failedRequests = counts?.failed_requests ?? (clientErrors + serverErrors);
  const statusTotal = statusFilter === "all"
    ? windowRequests
    : statusFilter === "success" ? counts?.success_requests ?? 0 : failedRequests;
  const slowRequests = totals?.latency_over_5s ?? 0;
  const latencySample = totals?.total_requests ?? windowRequests
  const slowRequestPercent = latencySample ? (slowRequests / latencySample) * 100 : 0;
  const volumeRows = (volumeTrend.data?.points ?? []).map((point) => ({
    day: formatTrendBucket(point.bucket_start, "day"),
    calls: point.totals.calls,
  }));
  const displayedDetail = detail.data && selectedSummary?.evidence_updated_at
    && selectedSummary.evidence_updated_at > (detail.data.evidence_updated_at ?? "")
    ? { ...detail.data, ...selectedSummary }
    : detail.data
  const pricedDetail = displayedDetail
    ? priceRequests([displayedDetail], models)[0]
    : null;
  return (
    <div className="finops-grid">
      <section className="finops-kpis span-3 trace-kpis" aria-label="请求摘要">
        <Kpi label="P50 时延" value={formatLatency(totals?.p50_latency_ms ?? 0)} change={null} note="典型响应时间" icon={Clock3} />
        <Kpi label="P95 时延" value={formatLatency(totals?.p95_latency_ms ?? 0)} change={null} note="长尾响应时间" icon={Timer} />
        <Kpi label="失败请求" value={countsUpdating ? "更新中" : failedRequests.toLocaleString(getIntlLocale())} change={null} note={countsUpdating ? "更新中" : `4xx ${clientErrors.toLocaleString(getIntlLocale())} · 5xx ${serverErrors.toLocaleString(getIntlLocale())}`} icon={ShieldAlert} />
        <Kpi label="≥5 秒请求" value={slowRequests.toLocaleString(getIntlLocale())} change={null} note={`${decimal.format(slowRequestPercent)}%`} icon={AlertTriangle} />
      </section>
      <section className="finops-panel trace-insight-panel span-2">
        <PanelTitle title="调用趋势" meta="每日" />
        <RequestVolumeTrendChart rows={volumeRows} />
      </section>
      <section className="finops-panel trace-insight-panel">
        <PanelTitle title="时延占比分布" meta={`P99 ${formatLatency(totals?.p99_latency_ms ?? 0)}`} />
        <RequestLatencyChart totals={totals} percentage />
      </section>
      <div className="trace-layout span-3">
        <section className="finops-panel trace-list" onScroll={(event) => {
          if (searchText.trim() || statusFilter !== "all") return
          const list = event.currentTarget
          if (list.scrollHeight - list.scrollTop - list.clientHeight <= 160) loadNextPage()
        }}>
          <PanelTitle title="请求记录" meta={countsUpdating ? "更新中" : `${logicalRows.length} / ${statusTotal} 条`} />
          <div className="trace-list-tools">
            <label>
              <Search size={14} />
              <input
                type="search"
                value={searchText}
                onChange={(event) => {
                  pinnedSelection.current = null
                  setSearchText(event.target.value)
                }}
                placeholder="搜索 ID、智能体、模型或人员"
                aria-label="搜索请求"
              />
            </label>
            <div className="trace-status-filter" aria-label="请求状态筛选">
              {(["all", "success", "error"] as const).map((value) => (
                <button
                  key={value}
                  type="button"
                  className={statusFilter === value ? "active" : ""}
                  onClick={() => {
                    pinnedSelection.current = null
                    setStatusFilter(value)
                  }}
                >
                  {value === "all" ? "全部" : value === "success" ? "成功" : "错误"}
                </button>
              ))}
            </div>
          </div>
          {logicalRows.map(renderTraceRow)}
          {unboundRows.length > 0 && (
            <div role="group" aria-label="未绑定的 Router 观测">
              <small><span>未绑定的 Router 观测</span> · {unboundRows.length}</small>
              {unboundRows.map(renderTraceRow)}
            </div>
          )}
          {!visibleRows.length && <div className="trace-no-results">没有符合条件的请求</div>}
          {query.hasNextPage && (searchText.trim() || statusFilter !== "all")
            ? <button type="button" className="trace-load-more" disabled={query.isFetchingNextPage} onClick={loadNextPage}>{query.isFetchingNextPage ? <><RefreshCw className="spin" size={12} />正在加载更多请求</> : "加载更多请求"}</button>
            : query.hasNextPage && <div className="trace-load-sentinel" aria-hidden="true" />}
          {query.isFetchingNextPage && <div className="trace-load-status" role="status"><RefreshCw className="spin" size={12} />正在加载更多请求</div>}
        </section>
        <section className="finops-panel trace-detail">
          <PanelTitle title="请求详情" />
          {!selected ? (
            <EmptyState
              title="选择一条请求"
              detail="查看业务归因、Token、状态和 APIM correlationId。"
            />
          ) : detail.isLoading ? (
            <LoadingState />
          ) : detail.error ? (
            <ErrorState error={detail.error} />
          ) : (
            pricedDetail && (
              <RequestTraceDetail request={pricedDetail} costAvailable={estimateRequestCost(pricedDetail, models) !== null} models={models} />
            )
          )}
        </section>
      </div>
    </div>
  );
}

type AdmissionWarning = { title: string; detail: string; tone: "blocked" | "warning"; code?: string };

const modelAdmissionWarnings: Record<string, AdmissionWarning> = {
  denied: {
    title: "模型未授权",
    detail: "该人员无权使用此模型",
    code: "model_not_assigned",
    tone: "blocked",
  },
  application_model_not_assigned: {
    title: "模型未授权",
    detail: "该应用无权使用此模型。",
    code: "application_model_not_assigned",
    tone: "blocked",
  },
  model_disabled: {
    title: "模型已停用",
    detail: "该模型已停用，请选择其他模型。",
    code: "model_disabled",
    tone: "blocked",
  },
  ledger_unavailable: {
    title: "未经模型校验",
    detail: "网关读取策略账本失败，本次调用按放行处理。用量照常入账，但当时的模型授权判断未生效。",
    tone: "warning",
  },
  model_unattributed: {
    title: "模型无法识别",
    detail: "本次调用未携带可识别的模型标识，模型访问策略无法比对，已按放行处理。",
    tone: "warning",
  },
};

const budgetDenialDetails: Record<string, string> = {
  budget_request_bound_exceeds_balance: "剩余预算不足以覆盖本次请求的预留额度。请缩短输入或降低最大输出 Token 数。",
  budget_exhausted: "预算已用尽。",
  budget_temporarily_reserved: "其他请求正在占用预算，请稍后重试。",
  budget_consumer_disabled: "该预算已停用。",
  application_monthly_token_budget_exhausted: "应用本月剩余预算不足以执行本次请求。",
};

const budgetAdmissionWarnings: Record<string, AdmissionWarning> = {
  denied: {
    title: "预算拦截",
    detail: "该人员本月额度已用尽，网关在调用模型前就拒绝了请求。未产生任何 Token 与费用。",
    tone: "blocked",
  },
  ledger_unavailable: {
    title: "未经预算校验",
    detail: "网关读取预算账本失败，本次调用按放行处理。用量照常入账，但当时的额度判断未生效。",
    tone: "warning",
  },
  ledger_write_failed: {
    title: "预留未写入",
    detail: "预算校验通过，但本次占用未写回账本。下一次同步前，该人员的额度会被少算这一笔。",
    tone: "warning",
  },
};

function TraceAdmissionWarning({ warning }: { warning: AdmissionWarning }) {
  return <div className="trace-error" data-tone={warning.tone}>
    <CircleAlert size={15} />
    <div>
      <b>{warning.title}</b>
      <span>{warning.detail}</span>
      {warning.code && <span data-no-localize>{warning.code}</span>}
    </div>
  </div>;
}

const routerDecisionLabels: Record<string, string> = {
  model_based_selection: "AI 判路由选中",
  model_based_fallback: "安全回退",
  interaction_sticky: "复用首轮模型",
  session_sticky: "会话粘性复用",
  weighted_selection_success: "权重分流命中",
  highest_priority_success: "最高优先级命中",
  fallback_success: "Fallback 命中",
  cost_limit_exceeded: "单价超限跳过",
  candidate_unavailable: "不可用跳过",
  provider_error: "失败触发回退",
};

const stickyBoundByLabels: Record<string, string> = {
  interaction: "x-interaction-id 绑定",
  session: "x-session-id 绑定",
  derived_interaction: "x-initiator 自动推导绑定",
};

const routerStrategyLabels: Record<string, string> = {
  priority: "优先级顺序",
  weighted: "加权选择",
  model_based: "模型判路由",
};

const conditionFieldLabels: Record<string, string> = {
  task_type: "任务类型",
  request_parameter: "请求内容",
  prompt_length: "问题长度",
  user_id: "用户标识",
  required_capability: "所需能力",
};

const conditionOperatorLabels: Record<string, string> = {
  equals: "=",
  not_equals: "≠",
  contains: "包含",
  matches_any: "匹配任一关键词",
  greater_than: ">",
  greater_than_or_equal: "≥",
  less_than: "<",
  less_than_or_equal: "≤",
  exists: "存在",
};

function RequestTraceDetail({
  request,
  costAvailable,
  models = [],
}: {
  request: UsageRequestDetail;
  costAvailable: boolean;
  models?: ManagedModel[];
}) {
  const { user: sessionUser } = useAuth();
  const routerConfig = useQuery({
    ...finopsQueries.modelRouter(request.router_id),
    enabled: Boolean(request.router_id && sessionUser?.role === "owner"),
  });
  const errorMessage = request.ingest_source === "policy"
    ? request.error_message === "API policy denied: Model is not assigned to this user"
      ? "该人员无权使用此模型"
      : request.error_message === "API policy denied: Role cannot use this runtime or model"
        ? "当前角色无权使用此运行时或模型"
        : request.error_message
    : request.error_message;
  const tokenTotal = Math.max(1, request.prompt_tokens + request.cached_tokens + request.completion_tokens);
  // Cache writes bill far above reads, so two requests with identical token counts can differ in
  // cost by an order of magnitude. The split is only shown once a write was actually reported.
  const cacheWrite = request.cache_write_tokens ?? 0;
  const cacheRead = Math.max(request.cached_tokens - cacheWrite, 0);
  // Both providers are normalized to "input excludes everything under cache_control", so this
  // number is routinely a handful of tokens while the real prompt sits in the cache buckets.
  // Labelling it plainly "输入" reads as a bug to anyone inspecting a cached request.
  const tokenSegments = cacheWrite > 0
    ? [
      { label: "未缓存输入", value: request.prompt_tokens, className: "prompt" },
      { label: "缓存读取", value: cacheRead, className: "cached" },
      { label: "缓存写入", value: cacheWrite, className: "cache-write" },
      { label: "输出", value: request.completion_tokens, className: "completion" },
    ]
    : [
      { label: "未缓存输入", value: request.prompt_tokens, className: "prompt" },
      { label: "缓存读取", value: cacheRead, className: "cached" },
      { label: "输出", value: request.completion_tokens, className: "completion" },
    ];
  const budgetCode = request.budget_admission ?? "";
  const budgetBlocked = (request.ingest_source === "eventhub"
    && request.ingest_error === "budget_pre_dispatch_denial" && budgetCode.startsWith("budget_"))
    || budgetCode === "application_monthly_token_budget_exhausted";
  const admissionWarning: AdmissionWarning | undefined = budgetBlocked
    ? { title: "预算拦截", detail: budgetDenialDetails[budgetCode] ?? "预算校验未通过，请求在调用模型前被拦截。", tone: "blocked", code: budgetCode }
    : budgetAdmissionWarnings[budgetCode];
  const modelWarning = modelAdmissionWarnings[request.model_admission ?? ""];
  const blockedBeforeModel = admissionWarning?.tone === "blocked" || modelWarning?.tone === "blocked";
  // Gateway-log reconciliation measures input/output but cannot measure streamed cache usage.
  // Keep those known buckets visible without presenting the legacy numeric cache zero as fact.
  const totalMeasured = blockedBeforeModel || (request.usage_available
    ?? (!request.estimated || Boolean(request.reconciled_at)));
  const breakdownUnknown = request.usage_breakdown_available === false && !blockedBeforeModel
  const inputOutputMeasured = totalMeasured && !breakdownUnknown
  const cacheUsageUnmeasured = !breakdownUnknown
    && request.ingest_error === "stream_cache_usage_unavailable";
  const state = usageState(!totalMeasured, request.timestamp);
  const usagePlaceholder = state === "pending" ? "待对账" : "不可用";
  const tokenValue = (item: (typeof tokenSegments)[number]) => {
    const cacheBucket = item.className === "cached" || item.className === "cache-write";
    if (breakdownUnknown) return "未实测";
    if (!inputOutputMeasured) return usagePlaceholder;
    if (cacheBucket && cacheUsageUnmeasured) return "未实测";
    return item.value.toLocaleString(getIntlLocale());
  };
  const traceSteps = request.ingest_source === "policy"
    ? [
        ...(request.request_source ? [{ label: request.request_source, raw: true }] : []),
        { label: "Cloud API 策略", raw: false },
      ]
    : [request.request_source, request.provider, request.runtime, request.ingest_source]
        .filter((step): step is string => Boolean(step))
        .map((label) => ({ label, raw: true }));
  const routerTotalLatency = request.router_attempts.reduce(
    (total, attempt) => total + (attempt.latency_ms ?? 0), 0,
  );
  const routerTotalTokens = request.router_attempts.reduce(
    (total, attempt) => total + (attempt.total_tokens ?? 0), 0,
  );
  const routerTotalCost = request.router_attempts.reduce(
    (total, attempt) => total + (attempt.estimated_cost ?? 0), 0,
  );
  const routerStrategy = request.router_attempts[0]?.strategy_type;
  const routerDecisionAttempt = request.router_attempts.find(
    (attempt) => attempt.attempt_role === "routing_decision",
  );
  const routerCandidateAttempts = request.router_attempts.filter(
    (attempt) => attempt.attempt_role !== "routing_decision",
  );
  const routerWinningAttempt = routerCandidateAttempts.find(
    (attempt) => attempt.outcome === "succeeded",
  ) ?? routerCandidateAttempts.at(-1);
  const routerCandidateLatency = routerCandidateAttempts.reduce(
    (total, attempt) => total + (attempt.latency_ms ?? 0), 0,
  );
  const conditionEvaluations = request.router_attempts.flatMap(
    (attempt) => attempt.condition_evaluations ?? [],
  ).filter((evaluation, index, all) =>
    all.findIndex((candidate) => candidate.node_id === evaluation.node_id) === index
  );
  const tracedRouterDefinition = routerConfig.data
    && routerConfig.data.version === request.router_version
    && !routerConfig.data.has_unpublished_changes
    ? routerConfig.data.definition
    : null;
  const tracedConditionNodes = new Map(
    (tracedRouterDefinition?.nodes ?? [])
      .filter((node) => node.type === "condition")
      .map((node) => [node.id, node]),
  );
  const isStickyHit = routerWinningAttempt?.decision_basis === "interaction_sticky"
    || routerWinningAttempt?.decision_basis === "session_sticky";
  const effectivePathLabel = isStickyHit
    ? "会话粘性复用"
    : conditionEvaluations.length > 0
      ? `条件分支 → ${routerStrategyLabels[routerStrategy ?? ""] ?? "优先级顺序"}`
      : (routerStrategyLabels[routerStrategy ?? ""] ?? "优先级顺序");
  const totalTimelineMs = Math.max(1, routerTotalLatency || request.latency_ms || 1);
  const decisionLatencyMs = routerDecisionAttempt?.latency_ms ?? 0;
  const decisionLatencySharePct = routerDecisionAttempt
    ? Math.min(100, (decisionLatencyMs / totalTimelineMs) * 100)
    : 0;
  const decisionOverheadLabel = routerDecisionAttempt
    ? `${formatLatency(decisionLatencyMs)} (${decisionLatencySharePct.toFixed(1)}%)`
    : isStickyHit
      ? "0 ms (会话直达 · 0%)"
      : conditionEvaluations.length > 0
        ? "0 ms (条件直达 · 0%)"
        : "0 ms (规则直达 · 0%)";
  const ganttSpans = (() => {
    const spans: Array<{
      id: string;
      stageLabel: string;
      modelLabel: string;
      detailLabel: string;
      tone: "rule" | "decision" | "selected" | "skipped" | "failed";
      startMs: number;
      durationMs: number;
      leftPct: number;
      widthPct: number;
      sharePct: number;
    }> = [];
    if (conditionEvaluations.length > 0) {
      spans.push({
        id: "gantt-condition",
        stageLabel: "条件分支评估",
        modelLabel: `${conditionEvaluations.length} 个规则节点`,
        detailLabel: conditionEvaluations.map((ev) => ev.matched ? "命中 Match" : "未命中 Else").join(" → "),
        tone: "rule",
        startMs: 0,
        durationMs: 0,
        leftPct: 0,
        widthPct: 2.2,
        sharePct: 0,
      });
    } else if (!routerDecisionAttempt) {
      spans.push({
        id: "gantt-direct-rule",
        stageLabel: isStickyHit ? "会话粘性路由" : "静态策略路由",
        modelLabel: isStickyHit ? "复用首轮模型" : (routerStrategyLabels[routerStrategy ?? ""] ?? "优先级顺序"),
        detailLabel: "内存零延时匹配",
        tone: "rule",
        startMs: 0,
        durationMs: 0,
        leftPct: 0,
        widthPct: 2.2,
        sharePct: 0,
      });
    }
    let cursorMs = 0;
    for (const attempt of request.router_attempts) {
      const isDecision = attempt.attempt_role === "routing_decision";
      const dur = Math.max(0, attempt.latency_ms ?? 0);
      const start = cursorMs;
      cursorMs += dur;
      const share = (dur / totalTimelineMs) * 100;
      const rawLeft = Math.min(97.5, (start / totalTimelineMs) * 100);
      const rawWidth = dur > 0 ? Math.max(2.5, share) : 2.0;
      const clampedWidth = Math.min(100 - rawLeft, rawWidth);
      spans.push({
        id: `gantt-attempt-${attempt.sequence}`,
        stageLabel: isDecision ? "智能判路由" : attempt.outcome === "succeeded" ? "目标模型推理" : "候选回退/跳过",
        modelLabel: attempt.model_name,
        detailLabel: isDecision
          ? (attempt.decision_protocol === "system_one" ? "System One 分类器" : "LLM JSON 分类器")
          : (attempt.decision_basis && routerDecisionLabels[attempt.decision_basis] ? routerDecisionLabels[attempt.decision_basis] : `HTTP ${attempt.status_code ?? 200}`),
        tone: isDecision ? "decision" : attempt.outcome === "succeeded" ? "selected" : attempt.outcome === "failed" || attempt.outcome === "latency_exceeded" ? "failed" : "skipped",
        startMs: start,
        durationMs: dur,
        leftPct: rawLeft,
        widthPct: clampedWidth,
        sharePct: share,
      });
    }
    return spans;
  })();
  return <div className="trace-detail-content">
    <div className={`trace-detail-hero ${request.router_name ? "has-router" : ""}`}>
      <span className={requestTraceFailed(request) ? "failed" : requestTraceSucceeded(request) ? "success" : ""}>
        {request.gateway_status_code ?? request.status_code ?? "未知"}
      </span>
      {request.router_name && <div className="trace-detail-router"><small>Router</small><b data-no-localize>{request.router_name} · v{request.router_version}</b></div>}
      <div><b data-no-localize>{request.selected_model_name ?? request.model_name}</b><small>{new Date(request.timestamp).toLocaleString(getIntlLocale())}</small></div>
      <strong>{formatLatency(request.latency_ms)}</strong>
    </div>
    {errorMessage && !admissionWarning?.code && !modelWarning?.code && <div className="trace-error"><CircleAlert size={15} /><div><b>{request.ingest_source === "policy" ? "策略拒绝" : "请求失败"}</b><span>{errorMessage}</span></div></div>}
    {request.provider_outcome && <section className="trace-detail-section">
      <h3>调用结果</h3>
      <dl className="trace-facts">
        <div><dt>模型</dt><dd>{providerOutcomeLabel(request.provider_outcome)}</dd></div>
        {request.provider_error_code && <div><dt>错误代码</dt>
          <dd><code>{request.provider_error_code}</code></dd>
        </div>}
      </dl>
    </section>}
    {admissionWarning && <TraceAdmissionWarning warning={admissionWarning} />}
    {modelWarning && <TraceAdmissionWarning warning={modelWarning} />}
    {request.platform_outcome && <TraceFacts title="调用结果" facts={[
      ["Turnstile", request.platform_outcome === "failed" ? "失败" : request.platform_outcome === "succeeded" ? "成功" : "未知"],
      ["Gateway", request.gateway_status_code == null ? request.ingest_source === "platform" ? "网关记录未匹配" : "未知" : String(request.gateway_status_code)],
    ]} />}
    {request.router_name && <section className="trace-detail-section trace-router-decision">
      <div className="trace-section-heading"><h3>Router 决策链路</h3><strong data-no-localize>{request.router_name} · v{request.router_version}</strong></div>
      {request.router_preview && <small>Router 结果待同步</small>}
      <dl className="trace-router-summary">
        <div><dt>最终命中模型</dt><dd data-no-localize>{request.selected_model_name ?? request.model_name}</dd></div>
        <div><dt>决策路径</dt><dd title={effectivePathLabel}>{effectivePathLabel}</dd></div>
        <div><dt>判路由开销</dt><dd>{decisionOverheadLabel}</dd></div>
        <div><dt>模型推理耗时</dt><dd>{formatLatency(routerCandidateLatency || request.latency_ms)}{routerCandidateAttempts.length > 1 ? ` (${routerCandidateAttempts.length} 次尝试)` : ""}</dd></div>
        <div><dt>端到端耗时 / Token</dt><dd>{formatLatency(routerTotalLatency)} · {routerTotalTokens.toLocaleString(getIntlLocale())}</dd></div>
        <div><dt>总估算费用</dt><dd>{costAvailable ? requestCost.format(routerTotalCost) : "未计价"}</dd></div>
      </dl>
      <div className="trace-router-gantt" aria-label="路由执行时序甘特图">
        <div className="trace-router-gantt-title">
          <b>阶段耗时甘特图 (Waterfall Timeline)</b>
        </div>
        <div className="trace-router-gantt-board">
          <div className="trace-router-gantt-scale" aria-hidden="true">
            <span>0 ms</span>
            <span>{formatLatency(Math.round(totalTimelineMs * 0.25))}</span>
            <span>{formatLatency(Math.round(totalTimelineMs * 0.5))}</span>
            <span>{formatLatency(Math.round(totalTimelineMs * 0.75))}</span>
            <span>{formatLatency(totalTimelineMs)}</span>
          </div>
          <div className="trace-router-gantt-labels">
            {ganttSpans.map((span) => <div className="trace-router-gantt-label" key={span.id} data-tone={span.tone} title={`${span.stageLabel} (${span.detailLabel})`}>
              <i className="trace-gantt-dot" aria-hidden="true" />
              <span>{span.stageLabel}</span>
              <small>{span.tone === "rule" ? span.modelLabel.split(" · ")[0] : <span data-no-localize title={span.modelLabel}>{span.modelLabel.split(" · ")[0]}</span>}</small>
            </div>)}
          </div>
          <div className="trace-router-gantt-canvas">
            <div className="trace-router-gantt-grid" aria-hidden="true"><i /><i /><i /></div>
            {ganttSpans.map((span) => <div className="trace-router-gantt-lane" key={span.id} data-tone={span.tone}>
              <div
                className="trace-router-gantt-bar"
                style={{ left: `${span.leftPct}%`, width: `${span.widthPct}%` }}
                title={`${span.stageLabel}: +${formatLatency(span.startMs)} → +${formatLatency(span.startMs + span.durationMs)} (${span.durationMs === 0 ? "< 1 ms" : formatLatency(span.durationMs)}, ${span.sharePct.toFixed(1)}%)`}
              />
            </div>)}
          </div>
          <div className="trace-router-gantt-metas">
            {ganttSpans.map((span) => <div className="trace-router-gantt-meta" key={span.id} data-tone={span.tone}>
              <strong>{span.durationMs === 0 ? "< 1 ms" : formatLatency(span.durationMs)}</strong>
              <small>{span.durationMs === 0 ? "0.0%" : `${span.sharePct.toFixed(1)}%`}</small>
            </div>)}
          </div>
        </div>
      </div>
      {conditionEvaluations.length > 0 && <div className="trace-routing-conditions-block" aria-label="路由条件评估">
        <div className="trace-subblock-header"><Workflow size={14} /><b>条件节点评估 (Condition)</b><span>{`共 ${conditionEvaluations.length} 项判断`}</span></div>
        <div className="trace-routing-conditions">
          {conditionEvaluations.map((evaluation) => {
            const condNode = tracedConditionNodes.get(evaluation.node_id);
            const nodeLabel = evaluation.node_label ?? condNode?.label;
            const comparisonValue = evaluation.expected !== undefined ? evaluation.expected : condNode?.condition?.value;
            const fieldName = conditionFieldLabels[evaluation.field] ?? evaluation.field;
            return <div className="trace-condition-eval-row" key={evaluation.node_id} data-matched={evaluation.matched}>
              <div className="trace-condition-eval-main">
                <b>{nodeLabel != null ? <span data-no-localize title={nodeLabel}>{nodeLabel}</span> : "Condition"}</b>
                <span className="trace-condition-expr">
                  <span>{fieldName}</span>
                  <code>({evaluation.field})</code>
                  <span>{conditionOperatorLabels[evaluation.operator] ?? evaluation.operator}</span>
                  {comparisonValue != null && <code>{String(comparisonValue)}</code>}
                </span>
              </div>
              <div className="trace-condition-eval-right">
                {evaluation.actual !== undefined && evaluation.actual !== null && <span className="trace-condition-actual" title={String(evaluation.actual)}><span>实测</span><code>{String(evaluation.actual).length > 36 ? `${String(evaluation.actual).slice(0, 36)}…` : String(evaluation.actual)}</code></span>}
                <strong className="trace-condition-badge">{evaluation.matched ? "命中 Match" : "未命中 Else"}</strong>
              </div>
            </div>;
          })}
        </div>
      </div>}
      <div className="trace-router-attempts" role="list" aria-label="模型路由器尝试链">
        {request.router_attempts.map((attempt) => {
          const isDecisionCall = attempt.attempt_role === "routing_decision";
          const probEntries = attempt.decision_probabilities
            ? Object.entries(attempt.decision_probabilities).sort((a, b) => b[1] - a[1])
            : [];
          return <div key={`${attempt.sequence}-${attempt.request_id ?? attempt.model_id}`} role="listitem" data-outcome={attempt.outcome} data-role={attempt.attempt_role ?? "candidate"}>
            <div className="trace-router-attempt-header">
              <span className="trace-attempt-seq">{attempt.sequence}</span>
              <div className="trace-router-attempt-identity">
                <div className="trace-attempt-title-row">
                  <span className={`trace-attempt-role-tag ${isDecisionCall ? "decision" : attempt.outcome === "succeeded" ? "selected" : "candidate"}`}>
                    {isDecisionCall ? "智能判路由" : attempt.outcome === "succeeded" ? "最终执行" : "候选跳过/失败"}
                  </span>
                  <b data-no-localize>{attempt.model_name}</b>
                  {!isDecisionCall && attempt.decision_basis && attempt.decision_basis !== "model_based_selection" && routerDecisionLabels[attempt.decision_basis] && <small className="trace-attempt-basis-badge">{routerDecisionLabels[attempt.decision_basis]}</small>}
                  {attempt.sticky_bound_by && stickyBoundByLabels[attempt.sticky_bound_by] && <small className="trace-attempt-protocol-badge" title={attempt.sticky_key ?? undefined}>{stickyBoundByLabels[attempt.sticky_bound_by]}</small>}
                </div>
                {attempt.outcome !== "succeeded" && attempt.reason && <em>{attempt.reason}</em>}
              </div>
              <code className="trace-attempt-reqid" title={attempt.request_id ?? undefined}>{attempt.request_id ?? "未发起模型请求"}</code>
            </div>
            <dl className="trace-router-attempt-metrics">
              {isDecisionCall ? <>
                <div><dt>步骤类型</dt><dd>路由分类器</dd></div>
                <div><dt>判路由置信度</dt><dd>{attempt.decision_confidence != null ? `${(attempt.decision_confidence * 100).toFixed(1)}%` : "—"}</dd></div>
                <div><dt>Token (入/出)</dt><dd>{attempt.total_tokens == null ? "—" : `${attempt.total_tokens.toLocaleString(getIntlLocale())} (${attempt.input_tokens ?? 0}/${attempt.output_tokens ?? 0})`}</dd></div>
                <div><dt>判路由费用</dt><dd>{attempt.estimated_cost == null ? "—" : requestCost.format(attempt.estimated_cost)}</dd></div>
                <div><dt>状态</dt><dd>{attempt.status_code ? `HTTP ${attempt.status_code}` : "未调用"}</dd></div>
                <div><dt>决策耗时</dt><dd>{attempt.latency_ms == null ? "—" : formatLatency(attempt.latency_ms)}</dd></div>
              </> : <>
                <div><dt>候选优先级</dt><dd>{attempt.priority != null ? `P${attempt.priority}` : "—"}</dd></div>
                <div><dt>{attempt.strategy_type === "weighted" ? "分流权重" : "路由限制"}</dt><dd>{attempt.strategy_type === "weighted" && attempt.weight != null ? `${attempt.weight}%` : attempt.max_cost_per_million != null ? `≤ $${attempt.max_cost_per_million}/M` : attempt.max_latency_ms != null ? `≤ ${attempt.max_latency_ms}ms` : "无额外上限"}</dd></div>
                <div><dt>Token (入/出)</dt><dd>{attempt.total_tokens == null ? "—" : `${attempt.total_tokens.toLocaleString(getIntlLocale())} (${attempt.input_tokens ?? 0}/${attempt.output_tokens ?? 0})`}</dd></div>
                <div><dt>推理费用</dt><dd>{attempt.estimated_cost == null ? "—" : requestCost.format(attempt.estimated_cost)}</dd></div>
                <div><dt>状态</dt><dd>{attempt.status_code ? `HTTP ${attempt.status_code}` : attempt.outcome === "cost_limit_exceeded" ? "成本约束跳过" : attempt.outcome === "unavailable" ? "不可用" : "未调用"}</dd></div>
                <div><dt>推理耗时</dt><dd>{attempt.latency_ms == null ? "—" : formatLatency(attempt.latency_ms)}</dd></div>
              </>}
            </dl>
            {isDecisionCall && probEntries.length > 0 && <div className="trace-decision-prob-list" aria-label="候选模型判路由概率">
              <div className="trace-decision-prob-header"><span>候选模型得分分布</span>{attempt.decision_confidence != null && <small>{`置信度 ${(attempt.decision_confidence * 100).toFixed(1)}%`}</small>}</div>
              {probEntries.map(([candidateId, prob]) => {
                const candidateName = models.find((item) => item.id === candidateId)?.display_name ?? candidateId.slice(0, 8);
                const isWinner = candidateId === attempt.selected_candidate_model_id;
                return <div className={`trace-decision-prob-row ${isWinner ? "winner" : ""}`} key={candidateId}>
                  <span className="trace-decision-prob-name"><b data-no-localize title={candidateName}>{candidateName}</b>{isWinner && <em>选中</em>}</span>
                  <div className="trace-decision-prob-bar"><i style={{ width: `${Math.max(2, Math.min(100, prob * 100))}%` }} /></div>
                  <strong className="trace-decision-prob-val">{(prob * 100).toFixed(1)}%</strong>
                </div>;
              })}
            </div>}
            {isDecisionCall && attempt.decision_system && <details className="trace-router-decision-evidence">
              <summary>查看判路由指令与校验摘要 (SHA-256)</summary>
              <dl>
                <div><dt>决策协议</dt><dd>{attempt.decision_protocol === "system_one" ? "System One" : "LLM JSON"}</dd></div>
                <div><dt>输入摘要</dt><dd title={attempt.decision_input_sha256 ?? undefined}>{`${attempt.decision_input_chars ?? 0} 字符 · ${attempt.decision_input_sha256 ? `${attempt.decision_input_sha256.slice(0, 12)}…` : "—"}`}</dd></div>
                <div><dt>输出摘要</dt><dd title={attempt.decision_response_sha256 ?? undefined}>{`${attempt.decision_response_chars ?? 0} 字符 · ${attempt.decision_response_sha256 ? `${attempt.decision_response_sha256.slice(0, 12)}…` : "—"}`}</dd></div>
                <div><dt>System SHA-256</dt><dd title={attempt.decision_system_sha256 ?? undefined}>{attempt.decision_system_sha256 ? `${attempt.decision_system_sha256.slice(0, 16)}…` : "—"}</dd></div>
              </dl>
              <pre>{attempt.decision_system}</pre>
            </details>}
          </div>;
        })}
      </div>
    </section>}
    <section className="trace-detail-section">
      <h3>处理链路</h3>
      <div className="trace-path">
        {traceSteps.map((step, index) => step.raw
          ? <span key={`raw-${step.label}-${index}`} data-no-localize>{step.label}</span>
          : <span key={`fixed-${step.label}-${index}`}>{step.label}</span>)}
      </div>
    </section>
    <section className="trace-detail-section">
      <div className="trace-section-heading"><h3>Token 构成</h3><strong>{totalMeasured ? `${cacheUsageUnmeasured ? "≥ " : ""}${request.total_tokens.toLocaleString(getIntlLocale())} tokens` : state === "pending" ? "等待对账回填" : "用量未实测"}</strong></div>
      <div className="trace-token-bar" aria-label="Token 构成">
        {!breakdownUnknown && tokenSegments.filter((item) => item.value > 0).map((item) => <i key={item.label} className={item.className} style={{ width: `${(item.value / tokenTotal) * 100}%` }} />)}
      </div>
      <dl className={`trace-token-facts columns-${tokenSegments.length}`}>
        {tokenSegments.map((item) => <div className={`trace-token-fact ${item.className}`} key={item.label}><dt>{item.label}</dt><dd>{tokenValue(item)}</dd></div>)}
        <div className="trace-token-cost">
          <dt>估算费用</dt>
          <dd>{breakdownUnknown ? "未计价" : !inputOutputMeasured ? usagePlaceholder : costAvailable || blockedBeforeModel ? `${cacheUsageUnmeasured ? "≥ " : ""}${requestCost.format(request.estimated_cost)}` : "未计价"}</dd>
          {inputOutputMeasured && costAvailable && !blockedBeforeModel && <dd className="trace-cost-calculation"><RequestCostCalculation request={request} /></dd>}
        </div>
      </dl>
      {cacheUsageUnmeasured && <p className="trace-token-note"><CircleAlert size={13} />流式缓存用量未实测；当前 Token 总量与费用均为下限。</p>}
    </section>
    <TraceFacts title="业务归因" localizeValues={false} facts={[
      ["组织", request.organization_name],
      ["部门", request.department_name],
      ["项目", request.project_name],
      ["智能体", request.agent_name],
      ["人员", request.user_name],
      ["工作流", request.workflow],
    ]} />
    <TraceFacts title="追踪标识" mono localizeValues={false} facts={[
      ["Request ID", request.request_id],
      ["Correlation ID", request.correlation_id],
      ["Upstream Request ID", request.upstream_request_id],
      ["Run ID", request.run_id],
      ["Turn", String(request.turn_index)],
    ]} />
  </div>
}

export function RequestCostCalculation({ request }: { request: UsageRequestDetail }) {
  const calculation = requestCostCalculation(request);
  if (!calculation) return <span className="trace-cost-unavailable">{request.router_attempts.length ? "多次调用费用见路由明细" : request.input_price_per_million === undefined ? "当前后端未提供历史单价" : "历史单价不可用"}</span>;
  const number = (value: number) => value.toLocaleString(getIntlLocale(), { maximumFractionDigits: 0 });
  const rate = (value: number) => value.toLocaleString(getIntlLocale(), { minimumFractionDigits: 2, maximumFractionDigits: 20 });
  const amount = (value: number) => value.toLocaleString(getIntlLocale(), { minimumFractionDigits: 8, maximumFractionDigits: 8 });
  const labels: Record<string, string> = { input: "未缓存输入", cached: "缓存读取", write: "缓存写入", output: "输出" };
  const tier = calculation.contextTier;
  const range = tier == null ? null : tier.max_input_tokens == null
    ? `${number(calculation.inputTokens)} > ${number(tier.min_input_tokens - 1)}`
    : `${tier.min_input_tokens ? `${number(tier.min_input_tokens)} ≤ ` : ""}${number(calculation.inputTokens)} ≤ ${number(tier.max_input_tokens)}`;
  return <div className="trace-cost-formula">
    {tier && <div className="trace-cost-tier">
      <strong>{tier.key === "short" ? "短上下文" : tier.key === "long" ? "长上下文" : tier.key}</strong>
      <span>{range} Tokens</span>
      {tier.input_range_source?.origin === "custom" && <span>管理员自定义</span>}
    </div>}
    <span className="trace-cost-unit">单价：USD / 百万 Tokens</span>
    <div className="trace-cost-expression" role="math" aria-label={`${calculation.lowerBound ? "C ≥ " : ""}(${calculation.terms.map(term => `${term.label ?? labels[term.bucket]} ${number(term.tokens)} × ${rate(term.rate)}`).join(" + ")}) ÷ 1,000,000 = ${amount(calculation.calculatedCost)} USD`}>
      {calculation.lowerBound && <span>C ≥</span>}
      <span className="trace-cost-fraction">
        <span className="trace-cost-numerator">{calculation.terms.map((term, index) => <span className="trace-cost-summand" key={term.bucket}>
          {index > 0 && <span aria-hidden="true">+</span>}
          <span className="trace-cost-term"><small>{term.label ?? labels[term.bucket]}</small><span>{number(term.tokens)} × {rate(term.rate)}</span></span>
        </span>)}</span>
        <span className="trace-cost-denominator">{number(1_000_000)}</span>
      </span>
      <strong className="trace-cost-result">= ${amount(calculation.calculatedCost)}</strong>
    </div>
    {!calculation.matchesRecordedCost && <span className="trace-cost-mismatch" role="alert"><span>费用与价格快照不一致</span> · ${amount(calculation.recordedCost)}</span>}
  </div>;
}

function TraceFacts({ title, facts, mono = false, localizeValues = true }: { title: string; facts: Array<[string, string | null | undefined]>; mono?: boolean; localizeValues?: boolean }) {
  return <section className="trace-detail-section">
    <h3>{title}</h3>
    <dl className={`trace-facts ${mono ? "mono" : ""}`}>
      {facts.map(([label, value]) => <div key={label}><dt>{label}</dt><dd data-no-localize={!localizeValues || undefined}>{value || "—"}</dd></div>)}
    </dl>
  </section>
}

export function TraceRow({
  item,
  active,
  onClick,
  costAvailable,
  attempt,
}: {
  item: UsageRequestSummary;
  active: boolean;
  onClick: () => void;
  costAvailable: boolean;
  attempt: { index: number; total: number } | undefined;
}) {
  const state = usageState(!(item.usage_available ?? item.total_tokens > 0), item.timestamp);
  const placeholder = state === "pending" ? "待对账" : "不可用";
  return (
    <button className={`trace-row ${active ? "active" : ""}`} onClick={onClick}>
      <span className={`trace-row-status ${requestTraceFailed(item) ? "failed" : requestTraceSucceeded(item) ? "success" : ""}`}>
        {item.gateway_status_code ?? item.status_code ?? "未知"}
        {item.provider_outcome && <small>{providerOutcomeLabel(item.provider_outcome)}</small>}
      </span>
      <div>
        <b data-no-localize>{item.router_name ? `${item.router_name} · v${item.router_version} · ${item.selected_model_name ?? item.model_name}` : item.model_name}</b>
        <code title={`Correlation ID: ${item.correlation_id ?? "未知"}`}>{attempt && attempt.total > 1 ? `#${attempt.index}/${attempt.total} · ${item.request_id}` : item.request_id}</code>
      </div>
      <small>{state === "measured" ? `${compact.format(item.total_tokens)} tokens` : placeholder}</small>
      <strong>
        {item.usage_breakdown_available === false ? "未计价" : state !== "measured" ? placeholder : costAvailable ? requestCost.format(item.estimated_cost) : "未计价"}
      </strong>
    </button>
  );
}
