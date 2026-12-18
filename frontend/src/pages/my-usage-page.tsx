import { useState } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"
import { CalendarDays, ChartColumnIncreasing, PanelLeft, RefreshCw } from "lucide-react"

import { userSettingsApi } from "../api/user-settings"
import { MonthPicker } from "../components/finops/month-picker"
import { Button } from "../components/ui/button"
import { useAuth } from "../providers/auth-provider"
import { useTimezone } from "../providers/timezone-provider"
import { BudgetSummary, DataState, UsageSummary } from "./user-settings-page"

export function MyUsagePage({ onToggleSidebar }: { onToggleSidebar: () => void }) {
  const { user } = useAuth()
  const { timezone } = useTimezone()
  const client = useQueryClient()
  const [period, setPeriod] = useState(() => new Date().toISOString().slice(0, 7))
  const [interval, setInterval] = useState<"day" | "hour">("day")
  const prefix = ["user-settings", user?.id] as const
  const budget = useQuery({ queryKey: [...prefix, "budget", period], queryFn: () => userSettingsApi.budget(period), staleTime: 30_000 })
  const usage = useQuery({ queryKey: [...prefix, "usage", period, interval, timezone], queryFn: () => userSettingsApi.usage(period, interval, timezone), staleTime: 30_000 })
  const busy = budget.isFetching || usage.isFetching
  const max = new Date().toISOString().slice(0, 7)
  const oldest = new Date(`${max}-01T00:00:00Z`)
  oldest.setUTCMonth(oldest.getUTCMonth() - 11)

  return <div className="finops-workspace user-settings-workspace my-usage-workspace">
    <header className="finops-header"><div>
      <Button variant="ghost" size="icon-sm" className="finops-sidebar-trigger" title="切换导航栏" aria-label="切换导航栏" onClick={onToggleSidebar}><PanelLeft size={16} /></Button>
      <span className="finops-header-icon"><ChartColumnIncreasing size={17} /></span><h1>我的用量</h1>
      <span className="user-settings-status">仅本人</span>
    </div><Button variant="ghost" size="icon-sm" title="刷新个人用量" aria-label="刷新个人用量" disabled={busy}
      onClick={() => void client.invalidateQueries({ queryKey: prefix })}>
      <RefreshCw size={15} className={busy ? "spin" : undefined} />
    </Button></header>
    <div className="finops-scroll-region"><div className="user-settings-content">
      <section className="user-settings-section"><div className="user-settings-section-heading"><h2>预算使用情况</h2>
        <div className="budget-period-control"><CalendarDays size={14} /><MonthPicker value={period} min={budget.data?.min_period ?? oldest.toISOString().slice(0, 7)} max={budget.data?.max_period ?? max} onChange={setPeriod} label="预算周期" ariaLabel="预算周期" /></div>
      </div><DataState loading={budget.isLoading} error={budget.error} onRetry={() => void budget.refetch()} updatedAt={budget.error ? budget.data?.generated_at : undefined}>
        {budget.data && <BudgetSummary budget={budget.data} />}
      </DataState></section>
      <section className="user-settings-section"><div className="user-settings-section-heading"><h2>使用统计</h2>
        <div className="usage-metric-segment" role="group" aria-label="图表粒度">
          <button type="button" className={interval === "day" ? "active" : ""} aria-pressed={interval === "day"} onClick={() => setInterval("day")}>每日</button>
          <button type="button" className={interval === "hour" ? "active" : ""} aria-pressed={interval === "hour"} onClick={() => setInterval("hour")}>小时</button>
        </div>
      </div><DataState loading={usage.isLoading} error={usage.error} onRetry={() => void usage.refetch()} updatedAt={usage.error ? usage.data?.generated_at : undefined}>
        {usage.data && <UsageSummary usage={usage.data} />}
      </DataState></section>
    </div></div>
  </div>
}
