import { useEffect, useId, useMemo, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import {
  AlertTriangle,
  Building2,
  CalendarDays,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  CircleGauge,
  CircleSlash2,
  Eye,
  Info,
  MoreHorizontal,
  PanelLeft,
  Pencil,
  Plus,
  RefreshCw,
  Save,
  Search,
  Trash2,
  UserRound,
  Users,
  WalletCards,
  X,
} from "lucide-react"

import { ApiError } from "../../../api/client"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogTitle,
} from "../../../components/ui/alert-dialog"
import { Button } from "../../../components/ui/button"
import { Checkbox } from "../../../components/ui/checkbox"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "../../../components/ui/dropdown-menu"
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "../../../components/ui/dialog"
import { Input } from "../../../components/ui/input"
import { Popover, PopoverContent, PopoverTrigger } from "../../../components/ui/popover"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "../../../components/ui/select"
import { MonthPicker } from "../../../components/finops/month-picker"
import { FieldHelp } from "../../../components/model-management/field-help"
import { Switch } from "../../../components/ui/switch"
import { ResizableGridTable } from "../../../components/ui/resizable-table"
import { Badge } from "../../../components/ui/badge"
import { directoryApi } from "../api/organization-management"
import {
  budgetDirectoryItems, budgetNavigationContext, budgetScopeDepartments, budgetScopeTeams, filterBudgetPeople,
  readDepartmentBudgetPeople, readTeamBudgetMembers, selectedBudgetDepartment,
  type BudgetDirectory, type BudgetDirectoryScope,
} from "../../../lib/budget-directory"
import type { DirectoryStatus, DirectoryUnit } from "../api/organization-management"
import { dataSource } from "../api"
import { getIntlLocale, useLocale, type LocalePreference } from "../../../locales/index"
import { finopsKeys, finopsQueries, invalidatePeopleBudgetDepartment, storePeopleModelPolicy } from "../queries"
import { useAuth } from "../../../providers/auth-provider"
import { FINOPS_NAVIGATE_EVENT, organizationPageUrl } from "../../../lib/navigation"
import type {
  BudgetMode,
  BudgetScopeType,
  DepartmentEnforcement,
  EnforcementMode,
  ManagedModel,
  PeopleBudgetFilter,
  TokenBudgetBulkWrite,
  TokenBudgetItem,
  TokenBudgetPeopleResponse,
  TokenBudgetResponse,
  TokenBudgetWrite,
} from "../types"

const scopeLabels: Record<BudgetScopeType, string> = {
  organization: "组织",
  department: "部门",
  user: "人员",
}

const statusLabels: Record<TokenBudgetItem["status"], string> = {
  unallocated: "未分配",
  healthy: "正常",
  warning: "预警",
  exceeded: "已超额",
  unverified: "用量未验证",
}

const currentPeriod = () => new Date().toISOString().slice(0, 7)

/** The selectable window, expressed as bounds rather than a list of options: the picker
 *  renders a year at a time and only needs to know where to stop. Same span as the flat
 *  list it replaced — a year back for review, a year forward for planning. */
function periodBoundsFor(period: string) {
  const current = new Date(`${period}-01T00:00:00Z`)
  const shifted = (months: number) => new Date(Date.UTC(
    current.getUTCFullYear(), current.getUTCMonth() + months, 1,
  )).toISOString().slice(0, 7)
  return { min: shifted(-12), max: shifted(12) }
}

function queryError(error: unknown) {
  return error instanceof Error ? error.message : String(error)
}

function formatTokens(value: number) {
  return new Intl.NumberFormat(getIntlLocale(), {
    notation: value >= 10_000 ? "compact" : "standard",
    maximumFractionDigits: 1,
  }).format(value)
}

function formatFullTokens(value: number) {
  return new Intl.NumberFormat(getIntlLocale()).format(value)
}

function formatBudgetUsd(value: string | number | null | undefined, fractionDigits = 2) {
  return value == null ? "--" : new Intl.NumberFormat(getIntlLocale(), {
    style: "currency", currency: "USD", minimumFractionDigits: fractionDigits, maximumFractionDigits: fractionDigits,
  }).format(Number(value))
}

function formatBudgetUsdInput(value: string | null | undefined) {
  if (!value) return ""
  const [whole, fraction = ""] = value.split(".")
  return `${whole}.${fraction.replace(/0+$/, "").padEnd(2, "0")}`
}

function budgetLimit(item: TokenBudgetItem, mode: BudgetMode = item.budget_mode ?? "tokens") {
  return mode === "usd" ? item.usd_limit == null ? null : Number(item.usd_limit) : item.token_limit
}

function budgetUsdMetric(item: TokenBudgetItem, field: "used_usd" | "remaining_usd" | "forecast_usd") {
  const value = item[field]
  if (field === "remaining_usd" && item.status === "unallocated") return "--"
  if (value != null) return formatBudgetUsd(value, field === "used_usd" ? 3 : 2)
  return field === "forecast_usd" ? "预测待计算" : "等待金额数据"
}

function formatDateTime(value: string) {
  return new Intl.DateTimeFormat(getIntlLocale(), {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value))
}

function sumLimits(items: TokenBudgetItem[], mode: BudgetMode = "tokens") {
  return items.reduce((total, item) => total + (
    (item.budget_mode ?? "tokens") === mode ? budgetLimit(item, mode) ?? 0 : 0
  ), 0)
}

function BudgetKpis({ data, scope }: { data: TokenBudgetResponse; scope?: TokenBudgetItem }) {
  const organizations = scope ? [scope] : data.items.filter((item) => item.scope_type === "organization")
  const tokenOrganizations = organizations.filter((item) => item.budget_mode !== "usd")
  const usdOrganizations = organizations.filter((item) => item.budget_mode === "usd")
  const allocatedBudget = sumLimits(organizations)
  const usedTokens = tokenOrganizations.reduce((total, item) => total + item.used_tokens, 0)
  const remainingTokens = allocatedBudget - usedTokens
  const assigned = data.items.filter((item) => budgetLimit(item) != null).length
  const atRisk = data.risk_count
  const forecastTokens = tokenOrganizations.reduce(
    (total, item) => total + item.forecast_tokens,
    0,
  )
  const usdTotal = (field: "usd_limit" | "used_usd" | "remaining_usd" | "forecast_usd") => {
    const available = usdOrganizations.filter(item => item[field] != null)
    return available.length ? available.reduce((total, item) => total + Number(item[field]), 0) : null
  }
  const skippedUsage = usdOrganizations.reduce((total, item) => total + (item.unpriced_usage_count ?? 0), 0)
  const pendingBudget = scope?.scope_type === "department" ? "等待部门预算" : "等待组织预算"
  const exceededBudget = scope?.scope_type === "department" ? "已超过部门预算" : "已超过组织预算"
  const amount = (tokens: number, field: "usd_limit" | "used_usd" | "remaining_usd" | "forecast_usd") => usdOrganizations.length
    ? `${tokenOrganizations.length ? `${formatTokens(tokens)} Token / ` : ""}${field !== "usd_limit" && usdTotal(field) == null
      ? field === "forecast_usd" ? "预测待计算" : "等待金额数据" : formatBudgetUsd(usdTotal(field), field === "used_usd" ? 3 : 2)}`
    : formatTokens(tokens)
  const kpis = [
    {
      label: scope ? scope.scope_type === "department" ? "部门预算" : "组织预算"
        : data.coverage === "department" ? "可见部门预算" : "组织总预算",
      value: allocatedBudget || usdOrganizations.length ? amount(allocatedBudget, "usd_limit") : "未分配",
      rawDetail: scope?.scope_name,
      detail: `${organizations.filter((item) => budgetLimit(item) != null).length} 个组织已配置`,
      icon: WalletCards,
    },
    {
      label: "本月已使用",
      value: amount(usedTokens, "used_usd"),
      detail: skippedUsage ? "仅统计已计费请求" : usdOrganizations.length ? tokenOrganizations.length ? "Token / USD" : "USD" : allocatedBudget
        ? `${Math.round((usedTokens / allocatedBudget) * 1000) / 10}% 预算消耗`
        : pendingBudget,
      icon: CircleGauge,
    },
    {
      label: "预算余额",
      value: allocatedBudget || usdOrganizations.length ? amount(remainingTokens, "remaining_usd") : "--",
      detail: skippedUsage ? "按已计费请求计算" : !allocatedBudget && !usdOrganizations.length ? pendingBudget : remainingTokens < 0 ? exceededBudget : "本周期剩余额度",
      icon: CheckCircle2,
    },
    {
      label: "月底预测",
      value: amount(forecastTokens, "forecast_usd"),
      detail: skippedUsage ? "按已计费请求计算" : usdOrganizations.length ? tokenOrganizations.length ? "Token / USD" : "USD" : allocatedBudget
        ? `${Math.round((forecastTokens / allocatedBudget) * 1000) / 10}% 预计使用率`
        : "按当前消耗速度",
      icon: CalendarDays,
    },
    {
      label: scope ? "可见预算覆盖" : "预算覆盖",
      value: `${assigned}/${data.items.length}`,
      detail: atRisk ? `${atRisk} 个范围需要关注` : skippedUsage ? "已计费请求未超额" : "当前无超额风险",
      icon: atRisk ? AlertTriangle : CheckCircle2,
    },
  ]
  return <><section className="finops-kpis budget-kpis">
    {kpis.map(({ label, value, detail, rawDetail, icon: Icon }) => <div key={label}>
      <span className="finops-kpi-icon"><Icon size={14} /></span>
      <label>{label}</label>
      <strong>{value}</strong>
      <small className={!rawDetail && (detail.includes("超过") || detail.includes("关注")) ? "up" : ""}>{rawDetail ? <span key="scope-name" data-no-localize>{rawDetail}</span> : <span key="detail-copy">{detail}</span>}</small>
    </div>)}
  </section>{skippedUsage > 0 && <div className="budget-cost-summary" role="status">
    <Info size={14} aria-hidden="true" /><span>金额仅统计已计费请求；已跳过</span>
    <strong data-no-localize>{skippedUsage}</strong><span>条未计费记录</span>
  </div>}</>
}

type BudgetConstraint = {
  minimum: number
  maximum: number | null
  childAllocated: number
  parentName: string | null
  parentLimit: number | null
}

function budgetConstraint(item: TokenBudgetItem, items: TokenBudgetItem[], mode: BudgetMode = item.budget_mode ?? "tokens"): BudgetConstraint {
  const childType = item.scope_type === "organization"
    ? "department"
    : item.scope_type === "department"
      ? "user"
      : null
  const childAllocated = childType
    ? sumLimits(items.filter(
        (candidate) => candidate.scope_type === childType && candidate.parent_scope_id === item.scope_id,
      ), mode)
    : 0
  if (item.scope_type === "organization") {
    return { minimum: Math.max(mode === "usd" ? 0.01 : 1, childAllocated), maximum: null, childAllocated, parentName: null, parentLimit: null }
  }
  const parentType = item.scope_type === "department" ? "organization" : "department"
  const parent = items.find(
    (candidate) => candidate.scope_type === parentType && candidate.scope_id === item.parent_scope_id,
  )
  const siblingAllocated = sumLimits(items.filter(
    (candidate) => candidate.scope_type === item.scope_type
      && candidate.parent_scope_id === item.parent_scope_id
      && candidate.scope_id !== item.scope_id,
  ), mode)
  const parentLimit = parent && (parent.budget_mode ?? "tokens") === mode ? budgetLimit(parent, mode) : null
  const maximum = parentLimit == null ? null : parentLimit - siblingAllocated
  return {
    minimum: Math.max(mode === "usd" ? 0.01 : 1, childAllocated),
    maximum,
    childAllocated,
    parentName: parent?.scope_name ?? null,
    parentLimit,
  }
}

function organizationUsdAllocationPreview(item: TokenBudgetItem, items: TokenBudgetItem[], amount: string) {
  if (!/^\d{1,16}(\.\d{1,2})?$/.test(amount) || !item.token_limit) return null
  const [whole, fraction = ""] = amount.split(".")
  const total = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0"))
  if (total <= 0n) return null
  const money = (cents: bigint) => {
    const absolute = cents < 0n ? -cents : cents
    return `${cents < 0n ? "-" : ""}${absolute / 100n}.${String(absolute % 100n).padStart(2, "0")}`
  }
  const departments = items.filter(candidate => candidate.scope_type === "department"
    && candidate.parent_scope_id === item.scope_id && candidate.token_limit != null)
  const amounts = new Map<TokenBudgetItem, bigint>([[item, total]])
  const remaining = new Map<TokenBudgetItem, bigint>([[item, total]])
  const allocate = (parent: TokenBudgetItem, child: TokenBudgetItem) => {
    const denominator = BigInt(parent.token_limit!) * 100n
    const rounded = (amounts.get(parent)! * BigInt(child.token_limit!) + denominator / 2n) / denominator
    const cents = (rounded < 1n ? 1n : rounded) * 100n
    amounts.set(child, cents)
    remaining.set(child, cents)
    remaining.set(parent, remaining.get(parent)! - cents)
  }
  for (const department of departments) {
    allocate(item, department)
    for (const person of items.filter(candidate => candidate.scope_type === "user"
      && candidate.parent_scope_id === department.scope_id && candidate.token_limit != null)) {
      allocate(department, person)
    }
  }
  return {
    departments: departments.map(department => ({
      scopeId: department.scope_id,
      scopeName: department.scope_name,
      usdLimit: money(amounts.get(department)!),
      unallocatedUsd: money(remaining.get(department)!),
    })),
    allocatedUsd: money(total - remaining.get(item)!),
    unallocatedUsd: money(remaining.get(item)!),
    shortfalls: [item, ...departments].filter(parent => remaining.get(parent)! < 0n)
      .map(parent => ({scopeId: parent.scope_id, scopeName: parent.scope_name,
        usd: money(-remaining.get(parent)!)})),
  }
}

function BudgetEditor({
  item,
  items,
  period,
  busy,
  saving = false,
  error,
  onClose,
  onSave,
  onDelete,
}: {
  item: TokenBudgetItem
  items: TokenBudgetItem[]
  period: string
  busy: boolean
  saving?: boolean
  error: string | null
  onClose: () => void
  onSave: (value: TokenBudgetWrite) => void
  onDelete: () => void
}) {
  const parentType = item.scope_type === "user" ? "department" : "organization"
  const parent = items.find(candidate => candidate.scope_type === parentType
    && candidate.scope_id === item.parent_scope_id)
  const inheritedMode = item.scope_type === "organization"
    ? item.budget_mode ?? "tokens" : parent?.budget_mode ?? item.budget_mode ?? "tokens"
  const [budgetMode, setBudgetMode] = useState<BudgetMode>(inheritedMode)
  const capabilities = useQuery({
    queryKey: ["apim", "budget-capabilities"],
    queryFn: () => dataSource.budgetCapabilities(),
    staleTime: 30_000,
    retry: false,
  })
  const usdUnavailable = capabilities.data?.usd_available !== true
  const capabilityMessage = capabilities.isPending ? "正在验证金额预算能力…"
    : capabilities.isError ? "暂时无法验证金额预算能力，请刷新后重试。"
      : capabilities.data?.message
  const switchingUnit = item.scope_type === "organization"
    && budgetLimit(item) != null && budgetMode !== (item.budget_mode ?? "tokens")
  const [tokenLimit, setTokenLimit] = useState(String(item.token_limit ?? ""))
  const [usdLimit, setUsdLimit] = useState(() => formatBudgetUsdInput(item.usd_limit))
  const previewRequired = switchingUnit && budgetMode === "usd"
  // The page list omits people, so a department's own allocations come from the full tree.
  const departmentScope = item.scope_type === "department"
  const allocationTree = useQuery({
    queryKey: [...finopsKeys.budgets(period), "allocation-preview"],
    queryFn: () => dataSource.budgets(period, true),
    enabled: previewRequired || departmentScope,
    staleTime: 0,
    retry: false,
  })
  const childrenLoading = departmentScope && allocationTree.isPending
  const constraint = budgetConstraint(
    item, departmentScope ? allocationTree.data?.items ?? items : items, budgetMode,
  )
  const [confirmRemove, setConfirmRemove] = useState(false)
  const allocationRoot = allocationTree.data?.items.find(candidate => candidate.scope_type === "organization"
    && candidate.scope_id === item.scope_id)
  const allocationPreview = previewRequired && allocationRoot
    ? organizationUsdAllocationPreview(allocationRoot, allocationTree.data!.items, usdLimit) : null
  const previewLoading = previewRequired && (allocationTree.isPending || allocationTree.isFetching)
  const previewBlocked = previewRequired && (previewLoading || allocationTree.isError
    || !allocationPreview || allocationPreview.shortfalls.length > 0)
  const amountLabel = (value: number) => budgetMode === "usd" ? formatBudgetUsd(value) : `${formatFullTokens(value)} Token`
  const [warningThreshold, setWarningThreshold] = useState(
    String(item.warning_threshold_percent),
  )
  const [formError, setFormError] = useState<string | null>(null)
  const submit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (budgetMode === "usd" && usdUnavailable) {
      setFormError(capabilityMessage ?? "金额预算尚未就绪。")
      return
    }
    const parsedLimit = Number(budgetMode === "usd" ? usdLimit : tokenLimit)
    const parsedThreshold = Number(warningThreshold)
    const validAmount = budgetMode === "usd"
      ? /^\d{1,16}(\.\d{1,2}0*)?$/.test(usdLimit)
      : Number.isSafeInteger(parsedLimit)
    if (!validAmount || !Number.isFinite(parsedLimit) || parsedLimit < constraint.minimum) {
      setFormError(budgetMode === "usd" ? "请输入有效的 USD 金额" : `Token 预算不能低于 ${formatFullTokens(constraint.minimum)}`)
      return
    }
    if (constraint.maximum != null && parsedLimit > constraint.maximum) {
      setFormError(budgetMode === "usd" ? "金额超过上级可分配余额" : `当前层级最多可分配 ${formatFullTokens(constraint.maximum)} Token`)
      return
    }
    if (previewBlocked) {
      setFormError("请先确认有效的分配预览")
      return
    }
    if (!Number.isInteger(parsedThreshold) || parsedThreshold < 1 || parsedThreshold > 100) {
      setFormError("预警阈值必须在 1% 到 100% 之间")
      return
    }
    onSave(budgetMode === "usd"
      ? { budget_mode: "usd", token_limit: null, usd_limit: usdLimit, warning_threshold_percent: parsedThreshold }
      : { token_limit: parsedLimit, warning_threshold_percent: parsedThreshold })
  }
  return <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose() }}>
    <DialogContent className="registry-editor-dialog budget-editor-dialog" finalFocus={false}>
      <form className="registry-editor" onSubmit={submit}>
        <DialogHeader className="registry-editor-header">
          <DialogTitle>{budgetLimit(item) == null ? "分配预算" : "调整预算"}</DialogTitle>
          <DialogDescription>{scopeLabels[item.scope_type]} · <span data-no-localize>{item.scope_name}</span></DialogDescription>
        </DialogHeader>
        <div className="registry-editor-body budget-editor-body">
          <div className="budget-editor-context">
            {constraint.parentName && <div><span>上级范围</span><strong data-no-localize>{constraint.parentName}</strong><small>{constraint.parentLimit == null ? "尚未分配预算" : amountLabel(constraint.parentLimit)}</small></div>}
            <div><span>已使用</span><strong>{item.budget_mode === "usd" ? budgetUsdMetric(item, "used_usd") : formatFullTokens(item.used_tokens)}</strong><small>{item.budget_mode === "usd" ? "USD" : "本自然月实际 Token"}</small></div>
            {item.scope_type !== "user" && <div><span>{previewRequired ? "切换后下级分配" : "下级已分配"}</span><strong>{previewRequired
              ? allocationPreview ? formatBudgetUsd(allocationPreview.allocatedUsd) : "--"
              : amountLabel(constraint.childAllocated)}</strong><small>调整后不可低于此值</small></div>}
          </div>
          <div className="registry-field">
            <span className="registry-field-label">预算单位</span>
            <Select value={budgetMode} items={[{ value: "tokens", label: "Token" }, { value: "usd", label: "USD" }]} onValueChange={(value) => {
              if (value === "usd" && usdUnavailable) return
              setBudgetMode(value as BudgetMode)
              setTokenLimit("")
              setUsdLimit("")
              setFormError(null)
            }} disabled={busy || item.scope_type !== "organization"}>
              <SelectTrigger aria-label="预算单位"><SelectValue /></SelectTrigger>
              <SelectContent><SelectItem value="tokens">Token</SelectItem><SelectItem value="usd" disabled={usdUnavailable}>USD</SelectItem></SelectContent>
            </Select>
            {usdUnavailable && <small role="status">{capabilityMessage}</small>}
            {switchingUnit && <small>保存后下级额度按原分配比例调整，已用消费不清零；网关结清旧请求后生效。</small>}
          </div>
          <label className="registry-field">
            <span className="registry-field-label">{budgetMode === "usd" ? "月度金额上限（USD）" : "Token 预算"}</span>
            <Input
              name={budgetMode === "usd" ? "usd_limit" : "token_limit"}
              type={budgetMode === "usd" ? "text" : "number"}
              min={budgetMode === "usd" ? undefined : constraint.minimum}
              max={constraint.maximum ?? undefined}
              step={budgetMode === "usd" ? undefined : "1"}
              inputMode={budgetMode === "usd" ? "decimal" : "numeric"}
              value={budgetMode === "usd" ? usdLimit : tokenLimit}
              onChange={(event) => {
                if (budgetMode === "usd") setUsdLimit(event.target.value)
                else setTokenLimit(event.target.value)
                setFormError(null)
              }}
              placeholder={budgetMode === "usd" ? "输入 USD 金额" : "输入本月 Token 额度"}
              required
              autoFocus
            />
            <small>{constraint.maximum == null
              ? amountLabel(constraint.minimum)
              : `${amountLabel(constraint.minimum)} - ${amountLabel(Math.max(constraint.minimum, constraint.maximum))}`}</small>
          </label>
          {previewRequired && <section className="budget-allocation-preview" aria-label="分配预览">
            <h3>分配预览</h3>
            {previewLoading ? <div className="budget-preview-status" role="status"><RefreshCw className="spin" size={14} /><span>正在加载分配预览</span></div>
              : allocationTree.isError ? <div className="registry-error" role="alert">分配预览暂不可用</div>
              : allocationPreview && <>
                <table><thead><tr><th>部门</th><th>预算额度</th><th>未分配余额</th></tr></thead>
                  <tbody>{allocationPreview.departments.map(department => <tr key={department.scopeId}>
                    <td data-no-localize>{department.scopeName}</td><td>{formatBudgetUsd(department.usdLimit)}</td><td>{formatBudgetUsd(department.unallocatedUsd)}</td>
                  </tr>)}</tbody></table>
                <div className="smh-notice budget-preview-balance" role="status" aria-live="polite">
                  <Info size={14} aria-hidden="true" />
                  <div className="smh-notice-copy">
                    <div className="budget-preview-total"><span>组织未分配余额</span><strong>{formatBudgetUsd(allocationPreview.unallocatedUsd)}</strong></div>
                    <small>下级预算按原比例四舍五入到整美元，已分配正额度至少 USD1。</small>
                  </div>
                </div>
                {allocationPreview.shortfalls.map(shortfall => <div className="registry-error" role="alert" key={shortfall.scopeId}>
                  <span data-no-localize>{shortfall.scopeName}</span><span>取整后额度不足</span><strong>{formatBudgetUsd(shortfall.usd)}</strong>
                </div>)}
              </>}
          </section>}
          <label className="registry-field">
            <span className="registry-field-label">预警阈值</span>
            <div className="budget-threshold-input"><Input
              name="warning_threshold_percent"
              type="number"
              min="1"
              max="100"
              step="1"
              inputMode="numeric"
              value={warningThreshold}
              onChange={(event) => setWarningThreshold(event.target.value)}
              required
            /><span>%</span></div>
            <small>实际使用或月底预测达到阈值时进入预警状态</small>
          </label>
          {(formError || error) && <div className="registry-error">{formError ?? error}</div>}
        </div>
        <DialogClose render={<Button type="button" variant="ghost" size="icon-sm" className="registry-editor-close" disabled={busy} />}><X size={16} /><span className="sr-only">关闭</span></DialogClose>
        <DialogFooter className="registry-editor-footer budget-editor-footer">
          <div>{budgetLimit(item) != null && <Button type="button" variant="destructive" disabled={busy || childrenLoading || constraint.childAllocated > 0} onClick={() => setConfirmRemove(true)} title={constraint.childAllocated > 0 ? "请先移除下级预算" : "移除预算"}><Trash2 size={14} />移除预算</Button>}</div>
          <div><DialogClose render={<Button type="button" variant="outline" disabled={busy} />}>取消</DialogClose><Button type="submit" aria-busy={saving || undefined} disabled={busy || childrenLoading || previewBlocked || (item.scope_type !== "organization" && constraint.parentLimit == null)}>{saving ? <RefreshCw className="spin" size={14} aria-hidden="true" /> : <Save size={14} />}保存预算</Button></div>
        </DialogFooter>
      </form>
      {confirmRemove && <RemoveBudgetConfirm name={item.scope_name} onCancel={() => setConfirmRemove(false)} onConfirm={() => { setConfirmRemove(false); onDelete() }} />}
    </DialogContent>
  </Dialog>
}

function RemoveBudgetConfirm({ name, onCancel, onConfirm }: {
  name: string
  onCancel: () => void
  onConfirm: () => void
}) {
  return <AlertDialog open onOpenChange={(open) => { if (!open) onCancel() }}>
    <AlertDialogContent className="model-delete-dialog">
      <div className="model-delete-body">
        <AlertDialogTitle>移除预算</AlertDialogTitle>
        <AlertDialogDescription><b data-no-localize>{name}</b> · <span>移除后本月预算将变为未分配，可随时重新分配。</span></AlertDialogDescription>
      </div>
      <AlertDialogFooter className="model-delete-footer">
        <AlertDialogCancel>取消</AlertDialogCancel>
        <AlertDialogAction variant="destructive" onClick={onConfirm}>移除预算</AlertDialogAction>
      </AlertDialogFooter>
    </AlertDialogContent>
  </AlertDialog>
}

function BudgetProgress({ item }: { item: TokenBudgetItem }) {
  const labelId = useId()
  const progress = Math.min(100, Math.max(0, item.usage_percent ?? 0))
  const usageStatus = item.usage_percent == null ? item.status
    : item.usage_percent >= 100 ? "exceeded"
    : item.usage_percent >= item.warning_threshold_percent ? "warning" : "healthy"
  return <div className="budget-progress-cell" data-label="已使用">
    <div><strong>{item.budget_mode === "usd" ? budgetUsdMetric(item, "used_usd") : formatFullTokens(item.used_tokens)}</strong><span>{item.usage_percent == null ? "--" : `${item.usage_percent}%`}</span></div>
    <span id={`${labelId}-name`} className="sr-only" data-no-localize>{item.scope_name}</span>
    <span id={`${labelId}-usage`} className="sr-only">已使用</span>
    <span className="budget-progress-track" data-status={usageStatus} role="progressbar" aria-labelledby={`${labelId}-name ${labelId}-usage`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={item.usage_percent == null ? undefined : progress}><i style={{ width: `${progress}%` }} /></span>
  </div>
}

function budgetStatusLabel(item: TokenBudgetItem) {
  return item.status === "warning" && (item.usage_percent ?? 0) < item.warning_threshold_percent
    && (item.forecast_percent ?? 0) >= item.warning_threshold_percent
    ? "预测预警" : statusLabels[item.status]
}

function BudgetRow({
  item,
  canManage,
  depth,
  expanded,
  hasChildren,
  onToggle,
  onEdit,
  onManagePeople,
  parentAllocated,
  enforcement,
  enforcementBusy,
  onToggleEnforcement,
  selected,
  onSelect,
  directoryStatus,
}: {
  item: TokenBudgetItem
  canManage: boolean
  depth: number
  expanded: boolean
  hasChildren: boolean
  onToggle: () => void
  onEdit: () => void
  onManagePeople?: () => void
  parentAllocated: boolean
  enforcement?: DepartmentEnforcement
  enforcementBusy?: boolean
  onToggleEnforcement?: (mode: EnforcementMode) => void
  selected: boolean
  onSelect: () => void
  directoryStatus: DirectoryStatus
}) {
  const labelId = useId()
  const ScopeIcon = item.scope_type === "organization"
    ? Building2
    : item.scope_type === "department"
      ? Users
      : UserRound
  const editDisabled = item.scope_type !== "organization" && !parentAllocated
  return <div className="budget-table-row" role="row" data-depth={depth} data-status={item.status}
    data-selected={selected || undefined} data-scope-id={item.scope_id} data-directory-status={directoryStatus}>
    <div className="budget-scope-cell" style={{ "--budget-depth": depth } as React.CSSProperties}>
      {hasChildren
        ? <button type="button" className="budget-tree-toggle" onClick={onToggle} aria-label={expanded ? "折叠" : "展开"} aria-expanded={expanded}>{expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}</button>
        : <span className="budget-tree-spacer" />}
      <button type="button" className="budget-scope-select" onClick={onSelect} aria-pressed={selected}>
        <span className="budget-scope-icon"><ScopeIcon size={14} /></span>
        <span><strong id={`${labelId}-name`} data-no-localize title={item.scope_name}>{item.scope_name}</strong><small>{scopeLabels[item.scope_type]}</small></span>
      </button>
      {directoryStatus !== "active" && <Badge variant="outline">已归档</Badge>}
    </div>
    <div className="budget-number-cell" data-label="预算"><strong>{item.budget_mode === "usd" ? formatBudgetUsd(item.usd_limit) : item.token_limit == null ? "--" : formatFullTokens(item.token_limit)}</strong><small>{budgetLimit(item) == null ? "尚未分配" : `预警 ${item.warning_threshold_percent}%`}</small></div>
    <BudgetProgress item={item} />
    <div className="budget-number-cell" data-label="剩余"><strong>{item.budget_mode === "usd" ? budgetUsdMetric(item, "remaining_usd") : item.remaining_tokens == null ? "--" : formatFullTokens(item.remaining_tokens)}</strong><small>{item.budget_mode === "usd" ? "USD" : "Token"}</small></div>
    <div className="budget-number-cell" data-label="月底预测"><strong>{item.budget_mode === "usd" ? budgetUsdMetric(item, "forecast_usd") : formatFullTokens(item.forecast_tokens)}</strong><small>{item.forecast_percent == null ? item.budget_mode === "usd" && item.usd_limit != null ? "预测待计算" : "未设置预算" : `${item.forecast_percent}% 预计使用`}</small></div>
    <div className="budget-status-cell"><span data-status={item.status}>{budgetStatusLabel(item)}</span></div>
    <div className="budget-enforce-cell" data-label="拦截">
      <span id={`${labelId}-enforcement`} className="sr-only">{enforcement?.mode === "block" ? "改为仅告警" : "改为拦截"}</span>
      {enforcement
        ? canManage ? <Switch
          checked={enforcement.mode === "block"}
          disabled={enforcementBusy}
          aria-labelledby={`${labelId}-name ${labelId}-enforcement`}
          title={enforcement.mode === "block" ? "拦截中：额度用尽的人员会被网关拒绝" : "仅告警：完整记账，不拦截"}
          onCheckedChange={(checked: boolean) => onToggleEnforcement?.(checked ? "block" : "audit")}
        /> : <span
          className="budget-enforcement-state"
          data-mode={enforcement.mode}
          title={enforcement.mode === "block" ? "拦截中：额度用尽的人员会被网关拒绝" : "仅告警：完整记账，不拦截"}
        >
          {enforcement.mode === "block" ? <CircleSlash2 aria-hidden="true" /> : <Eye aria-hidden="true" />}
          <span>{enforcement.mode === "block" ? "拦截" : "仅告警"}</span>
        </span>
        : <span className="budget-enforce-na">--</span>}
    </div>
    <div className="budget-row-actions">
      <span id={`${labelId}-actions`} className="sr-only">操作</span>
      {canManage && <DropdownMenu>
        <DropdownMenuTrigger render={<Button type="button" variant="ghost" size="icon-sm" className="budget-row-menu-trigger" aria-labelledby={`${labelId}-name ${labelId}-actions`} title="更多操作" />}>
          <MoreHorizontal size={15} />
          <span className="sr-only">更多操作</span>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" sideOffset={4} className="budget-row-menu-content">
          {onManagePeople && <DropdownMenuItem disabled={budgetLimit(item) == null} onClick={onManagePeople}><Users size={14} />管理人员预算</DropdownMenuItem>}
          <DropdownMenuItem disabled={editDisabled} onClick={onEdit}>{budgetLimit(item) == null ? <Plus size={14} /> : <Pencil size={14} />}{budgetLimit(item) == null ? "分配预算" : `编辑${scopeLabels[item.scope_type]}预算`}</DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>}
    </div>
  </div>
}

function BudgetTable({
  items,
  canManage,
  onEdit,
  onManagePeople,
  enforcement,
  enforcementBusy,
  onToggleEnforcement,
  directory,
  hideArchived,
  onHideArchivedChange,
  scope,
  onSelectScope,
}: {
  items: TokenBudgetItem[]
  canManage: boolean
  onEdit: (item: TokenBudgetItem) => void
  onManagePeople: (departmentId: string) => void
  enforcement: DepartmentEnforcement[]
  enforcementBusy: boolean
  onToggleEnforcement: (departmentId: string, mode: EnforcementMode) => void
  directory: BudgetDirectory
  hideArchived: boolean
  onHideArchivedChange: (value: boolean) => void
  scope: BudgetDirectoryScope | null
  onSelectScope: (scope: BudgetDirectoryScope) => void
}) {
  const { locale } = useLocale()
  const enforcementByDepartment = useMemo(
    () => new Map(enforcement.map((row) => [row.department_id, row])),
    [enforcement],
  )
  const [expanded, setExpanded] = useState<Set<string>>(new Set())
  const parentScopeId = scope?.type === "department"
    ? items.find(item => item.scope_type === "department" && item.scope_id === scope.id)?.parent_scope_id
    : null
  useEffect(() => {
    if (parentScopeId) setExpanded(current => current.has(parentScopeId)
      ? current : new Set([...current, parentScopeId]))
  }, [parentScopeId, scope?.id])
  const visibleItems = useMemo(() => budgetDirectoryItems(items, directory, hideArchived, locale),
    [items, directory, hideArchived, locale])
  const byKey = useMemo(
    () => new Map(items.map((item) => [`${item.scope_type}:${item.scope_id}`, item])),
    [items],
  )
  const rows = useMemo(() => {
    const result: Array<{ item: TokenBudgetItem; directoryStatus: DirectoryStatus; depth: number; hasChildren: boolean; parentAllocated: boolean }> = []
    const organizations = visibleItems.filter((item) => item.scope_type === "organization")
    for (const organization of organizations) {
      const departments = visibleItems.filter(
        (item) => item.scope_type === "department" && item.parent_scope_id === organization.scope_id,
      )
      result.push({ item: organization, directoryStatus: organization.directoryStatus, depth: 0, hasChildren: departments.length > 0, parentAllocated: true })
      if (!expanded.has(organization.scope_id)) continue
      for (const department of departments) {
        result.push({ item: department, directoryStatus: department.directoryStatus, depth: 1, hasChildren: false, parentAllocated: budgetLimit(organization) != null })
      }
    }
    return result
  }, [expanded, visibleItems])
  const toggle = (scopeId: string) => setExpanded((current) => {
    const next = new Set(current)
    if (next.has(scopeId)) next.delete(scopeId)
    else next.add(scopeId)
    return next
  })
  const assignedCount = items.filter((item) => budgetLimit(item) != null).length
  return <div className="budget-allocation-section">
    <div className="budget-section-heading">
      <div><h2>层级预算分配</h2><p>组织额度约束部门，部门额度约束人员</p></div>
      <div className="budget-section-controls"><label className="budget-archive-filter"><span id="budget-hide-archived-label">隐藏已归档</span>
        <Switch checked={hideArchived} aria-labelledby="budget-hide-archived-label" onCheckedChange={onHideArchivedChange} />
      </label><div className="budget-section-summary">
        <span><strong>{assignedCount}</strong><small>已配置</small></span>
        <i />
        <span><strong>{items.length - assignedCount}</strong><small>待分配</small></span>
      </div></div>
    </div>
    <section className="finops-panel budget-allocation-panel">
      <div className="budget-table-scroll">
        <ResizableGridTable className="budget-table" role="table" aria-label="预算层级" headerSelector=".budget-table-head" minWidths={[180, 100, 140, 160, 160, 94, 88, 52]}>
          <div className="budget-table-head" role="row"><span><span>范围</span></span><span><span>预算</span></span><span><span>已使用</span></span><span><span>剩余</span></span><span><span>月底预测</span></span><span><span>状态</span></span><span title="开启后额度用尽的人员会被网关拒绝"><span>拦截</span></span><span /></div>
          {rows.map(({ item, directoryStatus, depth, hasChildren, parentAllocated }) => <BudgetRow
            key={`${item.scope_type}:${item.scope_id}`}
            item={item}
            canManage={canManage}
            depth={depth}
            expanded={expanded.has(item.scope_id)}
            hasChildren={hasChildren}
            parentAllocated={parentAllocated}
            onToggle={() => toggle(item.scope_id)}
            directoryStatus={directoryStatus}
            selected={scope?.type === item.scope_type && scope.id === item.scope_id}
            onSelect={() => onSelectScope({ type: item.scope_type as BudgetDirectoryScope["type"], id: item.scope_id })}
            onEdit={() => onEdit(byKey.get(`${item.scope_type}:${item.scope_id}`) ?? item)}
            onManagePeople={item.scope_type === "department" ? () => onManagePeople(item.scope_id) : undefined}
            enforcement={item.scope_type === "department" ? enforcementByDepartment.get(item.scope_id) : undefined}
            enforcementBusy={enforcementBusy}
            onToggleEnforcement={item.scope_type === "department"
              ? (mode) => onToggleEnforcement(item.scope_id, mode)
              : undefined}
          />)}
        </ResizableGridTable>
      </div>
    </section>
  </div>
}

function BulkPeopleEditor({
  people,
  models,
  selection,
  selectedIds,
  query,
  status,
  busy,
  error,
  onClose,
  onSave,
  onRemove,
}: {
  people: TokenBudgetPeopleResponse
  models: ManagedModel[]
  selection: "ids" | "all_matching"
  selectedIds: string[]
  query: string
  status: PeopleBudgetFilter
  busy: boolean
  error: string | null
  onClose: () => void
  onSave: (write: TokenBudgetBulkWrite) => void
  onRemove: (personId: string) => void
}) {
  const targetCount = selection === "all_matching" ? people.total : selectedIds.length
  const singlePerson = selection === "ids" && selectedIds.length === 1
    ? people.items.find((item) => item.scope_id === selectedIds[0])
    : undefined
  // The balance check is exact only when every selected person is on this page.
  const selectedItems = selection === "all_matching"
    ? people.total <= people.items.length ? people.items : null
    : selectedIds.every((id) => people.items.some((item) => item.scope_id === id))
      ? people.items.filter((item) => selectedIds.includes(item.scope_id)) : null
  const [confirmRemove, setConfirmRemove] = useState(false)
  const [updateBudget, setUpdateBudget] = useState(
    singlePerson ? budgetLimit(singlePerson) != null : true,
  )
  const [updateModels, setUpdateModels] = useState(
    singlePerson?.model_policy_configured ?? false,
  )
  const [mode, setMode] = useState<"fixed" | "equal_remaining">("fixed")
  const [tokenLimit, setTokenLimit] = useState(
    singlePerson?.token_limit == null ? "" : String(singlePerson.token_limit),
  )
  const usdMode = people.department_usd_limit != null
  const [usdLimit, setUsdLimit] = useState(() => formatBudgetUsdInput(singlePerson?.usd_limit))
  const [threshold, setThreshold] = useState(
    String(singlePerson?.warning_threshold_percent ?? 80),
  )
  const availableModelIds = useMemo(
    () => new Set(models.map((model) => model.id)),
    [models],
  )
  const [modelIds, setModelIds] = useState<Set<string>>(
    () => new Set((singlePerson?.allowed_model_ids ?? []).filter((id) => availableModelIds.has(id))),
  )
  const [formError, setFormError] = useState<string | null>(null)
  const submit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!updateBudget && !updateModels) {
      setFormError("请选择要更新的预算或模型访问")
      return
    }
    const parsedThreshold = Number(threshold)
    const parsedLimit = Number(tokenLimit)
    if (updateBudget && (!Number.isInteger(parsedThreshold) || parsedThreshold < 1 || parsedThreshold > 100)) {
      setFormError("预警阈值必须在 1% 到 100% 之间")
      return
    }
    if (updateBudget && mode === "fixed" && (usdMode
      ? !/^\d{1,16}(\.\d{1,2}0*)?$/.test(usdLimit) || Number(usdLimit) <= 0
      : !Number.isSafeInteger(parsedLimit) || parsedLimit < 1)) {
      setFormError(usdMode ? "请输入有效的 USD 金额" : "请输入大于 0 的每人 Token 额度")
      return
    }
    if (updateBudget && mode === "fixed" && selectedItems) {
      if (usdMode) {
        const cents = (value: string | null | undefined) => Math.round(Number(value ?? 0) * 100)
        const available = cents(people.department_available_usd)
          + selectedItems.reduce((total, item) => total + cents(item.usd_limit), 0)
        if (cents(usdLimit) * targetCount > available) {
          setFormError("金额超过上级可分配余额")
          return
        }
      } else if (people.department_available_tokens != null) {
        const available = people.department_available_tokens
          + selectedItems.reduce((total, item) => total + (item.token_limit ?? 0), 0)
        if (parsedLimit * targetCount > available) {
          setFormError(`当前层级最多可分配 ${formatFullTokens(available)} Token`)
          return
        }
      }
    }
    onSave({
      department_id: people.department_id,
      selection,
      user_ids: selection === "ids" ? selectedIds : [],
      query: selection === "all_matching" ? query : undefined,
      status,
      allocation_mode: updateBudget ? mode : "preserve",
      ...(usdMode && updateBudget ? { budget_mode: "usd" as const } : {}),
      token_limit: updateBudget && mode === "fixed" && !usdMode ? parsedLimit : undefined,
      usd_limit: updateBudget && mode === "fixed" && usdMode ? usdLimit : undefined,
      warning_threshold_percent: parsedThreshold,
      model_ids: updateModels ? [...modelIds].filter((id) => availableModelIds.has(id)) : undefined,
    })
  }
  const projected = updateBudget && mode === "fixed" && Number(tokenLimit) > 0
    ? Number(tokenLimit) * targetCount
    : null
  return <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose() }}>
    <DialogContent className="registry-editor-dialog people-bulk-dialog" finalFocus={false}>
      <form className="registry-editor" onSubmit={submit}>
        <DialogHeader className="registry-editor-header">
          <DialogTitle>人员预算与模型访问</DialogTitle>
          <DialogDescription><span data-no-localize>{people.department_name}</span> · {targetCount.toLocaleString(getIntlLocale())} 人</DialogDescription>
        </DialogHeader>
        <div className="registry-editor-body people-bulk-body">
          <div className="people-bulk-summary">
            <div><span>部门预算</span><strong>{usdMode ? formatBudgetUsd(people.department_usd_limit) : people.department_token_limit == null ? "--" : formatFullTokens(people.department_token_limit)}</strong></div>
            <div><span>已分配</span><strong>{usdMode ? formatBudgetUsd(people.department_allocated_usd) : formatFullTokens(people.department_allocated_tokens)}</strong></div>
            <div><span>当前可用</span><strong>{usdMode ? formatBudgetUsd(people.department_available_usd) : people.department_available_tokens == null ? "--" : formatFullTokens(people.department_available_tokens)}</strong></div>
          </div>
          <label className="people-update-toggle"><Checkbox checked={updateBudget} onCheckedChange={(checked) => setUpdateBudget(checked === true)} /><span><b>更新月度预算</b><small>{usdMode ? "USD" : "按当前预算周期保存 Token 额度"}</small></span></label>
          {updateBudget && <div className="registry-field">
            <span className="registry-field-label">分配方式</span>
            <div className="people-allocation-modes">
              <button type="button" className={mode === "fixed" ? "active" : ""} onClick={() => setMode("fixed")}>每人固定额度</button>
              <button type="button" className={mode === "equal_remaining" ? "active" : ""} onClick={() => setMode("equal_remaining")}>均分可用额度</button>
            </div>
          </div>}
          {updateBudget && mode === "fixed" && <label className="registry-field">
            <span className="registry-field-label">{usdMode ? "月度金额上限（USD）" : "每人 Token 预算"}</span>
            <Input name={usdMode ? "usd_limit" : "token_limit"} type={usdMode ? "text" : "number"} min={usdMode ? undefined : "1"} step={usdMode ? undefined : "1"} inputMode={usdMode ? "decimal" : "numeric"} value={usdMode ? usdLimit : tokenLimit} onChange={(event) => usdMode ? setUsdLimit(event.target.value) : setTokenLimit(event.target.value)} placeholder={usdMode ? "输入 USD 金额" : "例如 50,000"} autoFocus />
            <small>{usdMode ? "USD" : projected == null ? "为所有选中人员设置相同额度" : `本次合计 ${formatFullTokens(projected)} Token`}</small>
          </label>}
          {updateBudget && mode === "equal_remaining" && <div className="people-equal-notice">{`系统会扣除未选中人员的现有额度，再将可用预算平均分配给这 ${targetCount.toLocaleString(getIntlLocale())} 人。`}</div>}
          {updateBudget && <label className="registry-field">
            <span className="registry-field-label">预警阈值</span>
            <div className="budget-threshold-input"><Input type="number" min="1" max="100" step="1" inputMode="numeric" value={threshold} onChange={(event) => setThreshold(event.target.value)} /><span>%</span></div>
          </label>}
          <label className="people-update-toggle"><Checkbox checked={updateModels} disabled={models.length === 0} onCheckedChange={(checked) => setUpdateModels(checked === true)} /><span><b>更新模型访问</b><small>长期有效，不随预算月份变化</small></span></label>
          {updateModels && <ModelAccessPicker models={models} selectedIds={modelIds} onChange={setModelIds} />}
          {(formError || error) && <div className="registry-error">{formError ?? error}</div>}
        </div>
        <DialogClose render={<Button type="button" variant="ghost" size="icon-sm" className="registry-editor-close" disabled={busy} />}><X size={16} /><span className="sr-only">关闭</span></DialogClose>
        <DialogFooter className="registry-editor-footer budget-editor-footer">
          <div>{singlePerson && budgetLimit(singlePerson) != null && <Button type="button" variant="destructive" disabled={busy} onClick={() => setConfirmRemove(true)}><Trash2 size={14} />移除预算</Button>}</div>
          <div><DialogClose render={<Button type="button" variant="outline" disabled={busy} />}>取消</DialogClose><Button type="submit" disabled={busy || targetCount === 0}><Save size={14} />保存分配</Button></div>
        </DialogFooter>
      </form>
      {confirmRemove && singlePerson && <RemoveBudgetConfirm name={singlePerson.scope_name} onCancel={() => setConfirmRemove(false)} onConfirm={() => { setConfirmRemove(false); onRemove(singlePerson.scope_id) }} />}
    </DialogContent>
  </Dialog>
}

function ModelAccessPicker({
  models,
  selectedIds,
  onChange,
}: {
  models: ManagedModel[]
  selectedIds: Set<string>
  onChange: (ids: Set<string>) => void
}) {
  const labelId = useId()
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState("")
  const normalizedSearch = search.trim().toLocaleLowerCase()
  const filteredModels = models.filter((model) => !normalizedSearch || `${model.display_name} ${model.model_key} ${model.provider_name}`.toLocaleLowerCase().includes(normalizedSearch))
  const selectedModel = selectedIds.size === 1
    ? models.find((model) => selectedIds.has(model.id))
    : undefined
  const triggerLabel = selectedIds.size === 0
    ? "禁止全部模型"
    : selectedModel?.display_name ?? `已选 ${selectedIds.size.toLocaleString(getIntlLocale())} 个模型`
  const toggleModel = (modelId: string, checked: boolean) => {
    const next = new Set(selectedIds)
    if (checked) next.add(modelId)
    else next.delete(modelId)
    onChange(next)
  }
  return <div className="registry-field people-model-access-field">
    <span className="registry-field-label">允许使用的模型</span>
    <Popover open={open} onOpenChange={(next) => { setOpen(next); if (!next) setSearch("") }}>
      <PopoverTrigger className="people-model-select-trigger" aria-label="选择允许模型">
        <span><b>{selectedModel ? <span data-no-localize>{selectedModel.display_name}</span> : triggerLabel}</b><small>{selectedIds.size === 0 ? "明确禁止所选人员调用任何模型" : "长期有效"}</small></span>
        <ChevronDown size={14} />
      </PopoverTrigger>
      <PopoverContent className="people-model-select-content" align="start">
        <label className="people-model-search"><Search size={14} /><Input autoFocus value={search} onChange={(event) => setSearch(event.target.value)} placeholder="搜索模型或提供方" aria-label="搜索允许模型" /></label>
        <div className="people-model-select-actions"><span>{selectedIds.size.toLocaleString(getIntlLocale())} / {models.length.toLocaleString(getIntlLocale())} 已选</span><button type="button" onClick={() => onChange(new Set(models.map((model) => model.id)))}>全选可用</button><button type="button" onClick={() => onChange(new Set())}>清空</button></div>
        <div className="people-model-select-list" role="group" aria-label="允许模型选项">
          {filteredModels.map((model) => <div className="people-model-option" key={model.id} onClick={(event) => { if (!(event.target as HTMLElement).closest('[data-slot="checkbox"]')) toggleModel(model.id, !selectedIds.has(model.id)) }}><span className="sr-only" id={`${labelId}-select-${model.id}`}>选择模型</span><Checkbox checked={selectedIds.has(model.id)} onCheckedChange={(checked) => toggleModel(model.id, checked === true)} aria-labelledby={`${labelId}-select-${model.id} ${labelId}-name-${model.id}`} /><span><b data-no-localize id={`${labelId}-name-${model.id}`}>{model.display_name}</b><small data-no-localize>{model.provider_name} · {model.model_key}</small></span></div>)}
          {filteredModels.length === 0 && <div className="people-model-empty">没有匹配的模型</div>}
        </div>
      </PopoverContent>
    </Popover>
  </div>
}

function PeopleBudgetWorkspace({
  period,
  canManage,
  departments,
  models,
  scope,
  scopeName,
  teams,
  teamId,
  onTeamChange,
}: {
  period: string
  canManage: boolean
  departments: TokenBudgetItem[]
  models: ManagedModel[]
  scope: BudgetDirectoryScope
  scopeName: string
  teams: DirectoryUnit[]
  teamId: string
  onTeamChange: (teamId: string) => void
}) {
  const { locale } = useLocale()
  const labelId = useId()
  const queryClient = useQueryClient()
  const [search, setSearch] = useState("")
  const [debouncedSearch, setDebouncedSearch] = useState("")
  const [status, setStatus] = useState<PeopleBudgetFilter>("all")
  const [offset, setOffset] = useState(0)
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set())
  const [bulkOpen, setBulkOpen] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const limit = 50
  const selectedTeam = teams.find(row => row.id === teamId)
  const departmentIds = departments.map(row => row.scope_id)
  const people = useQuery({
    queryKey: ["finops", "budgets", "people", period, "directory-scope", departmentIds],
    queryFn: () => readDepartmentBudgetPeople(departmentIds, (id, start, size) =>
      dataSource.peopleBudgets(period, id, "", "all", start, size)),
  })
  const teamMembers = useQuery({
    queryKey: ["directory", "budget-team-members", teamId],
    queryFn: () => readTeamBudgetMembers(cursor => directoryApi.people({ team_id: teamId, cursor })),
    enabled: Boolean(teamId),
  })
  const filteredItems = useMemo(() => filterBudgetPeople(
    people.data?.items ?? [], debouncedSearch, status,
    teamId ? teamMembers.data ?? new Set<string>() : null, locale,
  ), [people.data, debouncedSearch, status, teamId, teamMembers.data, locale])
  const departmentId = selectedBudgetDepartment(people.data?.items ?? [], selectedIds)
  const bulkPeople = people.data?.departments.find(row => row.department_id === departmentId)
  const useAllMatching = selectedIds.size > 500 && !teamId && !debouncedSearch
    && selectedIds.size === filteredItems.length && Boolean(bulkPeople)
  const selectionTooLarge = selectedIds.size > 500 && !useAllMatching
  const bulk = useMutation({
    mutationFn: ({ period: submittedPeriod, write }: { period: string; write: TokenBudgetBulkWrite }) =>
      dataSource.bulkSavePeopleBudgets(submittedPeriod, write),
    onSuccess: async (result, { period: submittedPeriod, write }) => {
      await storePeopleModelPolicy(queryClient, submittedPeriod, write, result)
      if (period === submittedPeriod && departmentId === write.department_id) {
        setBulkOpen(false)
        setSelectedIds(new Set())
        const changes = [
          result.token_limit_per_user != null ? "预算" : null,
          result.model_policy_updated_count > 0 ? "模型访问" : null,
        ].filter(Boolean).join("和")
        setNotice(`已为 ${result.updated_count.toLocaleString(getIntlLocale())} 人更新${changes}`)
      }
      void invalidatePeopleBudgetDepartment(queryClient, submittedPeriod, write.department_id)
      void queryClient.invalidateQueries({ queryKey: finopsKeys.budgets(submittedPeriod) })
    },
  })
  const removePerson = useMutation({
    mutationFn: (personId: string) => dataSource.deleteBudget(period, "user", personId),
    onSuccess: (data) => {
      setBulkOpen(false)
      setSelectedIds(new Set())
      setNotice("已移除人员预算")
      queryClient.setQueryData(finopsKeys.budgets(period), data)
      void queryClient.invalidateQueries({ queryKey: ["finops", "budgets", "people", period] })
    },
  })
  useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedSearch(search.trim()), 250)
    return () => window.clearTimeout(timeout)
  }, [search])
  useEffect(() => {
    setOffset(0)
    setSelectedIds(new Set())
    setNotice(null)
    bulk.reset()
    removePerson.reset()
  }, [scope.type, scope.id, teamId, debouncedSearch, status])
  const pageItems = filteredItems.slice(offset, offset + limit)
  const pageIds = pageItems.map((item) => item.scope_id)
  const allPageSelected = pageIds.length > 0 && pageIds.every((id) => selectedIds.has(id))
  const somePageSelected = pageIds.some((id) => selectedIds.has(id))
  const selectedCount = selectedIds.size
  const fetching = people.isFetching || Boolean(teamId && teamMembers.isFetching)
  const loading = people.isLoading || Boolean(teamId && teamMembers.isPending)
  const peopleError = people.error || teamMembers.error
  const counts = {
    assigned: filteredItems.filter(row => budgetLimit(row) != null).length,
    models: filteredItems.filter(row => row.model_policy_configured).length,
    risk: filteredItems.filter(row => row.status === "warning" || row.status === "exceeded").length,
  }
  const setPageSelected = (checked: boolean) => {
    setSelectedIds((current) => {
      const next = new Set(current)
      for (const id of pageIds) {
        if (checked) next.add(id)
        else next.delete(id)
      }
      return next
    })
  }
  const togglePerson = (id: string, checked: boolean) => {
    setSelectedIds((current) => {
      const next = new Set(current)
      if (checked) next.add(id)
      else next.delete(id)
      return next
    })
  }
  const total = filteredItems.length
  const pageStart = total === 0 ? 0 : offset + 1
  const pageEnd = Math.min(offset + limit, total)
  return <section className="finops-panel people-budget-panel">
    <div className="people-budget-heading">
      <div><h2>人员预算与模型</h2><FieldHelp>月度预算与长期模型访问分开管理。</FieldHelp></div>
      <div className="people-budget-summary">{people.data && !loading && !peopleError && <><span>{`${counts.assigned.toLocaleString(getIntlLocale())} 预算已配置`}</span><i /><span>{`${counts.models.toLocaleString(getIntlLocale())} 模型已配置`}</span>{counts.risk > 0 && <><i /><span className="risk">{`${counts.risk.toLocaleString(getIntlLocale())} 风险`}</span></>}</>}</div>
    </div>
    <div className="people-budget-scope"><span>{scope.type === "organization" ? "组织" : "部门"}</span><strong data-no-localize>{scopeName}</strong></div>
    <div className="people-budget-toolbar">
      <Select value={teamId || "all"} onValueChange={(value) => value && onTeamChange(value === "all" ? "" : value)}>
        <SelectTrigger aria-label="人员预算团队" className="people-team-trigger"><SelectValue>{selectedTeam ? <span data-no-localize title={selectedTeam.name}>{selectedTeam.name}</span> : "全部团队"}</SelectValue></SelectTrigger>
        <SelectContent align="start" alignItemWithTrigger={false}><SelectItem value="all">全部团队</SelectItem>
          {teams.map(row => <SelectItem key={row.id} value={row.id} data-no-localize>{row.name}</SelectItem>)}
        </SelectContent>
      </Select>
      <label className="people-search"><Search size={14} /><Input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="搜索姓名或邮箱" aria-label="搜索人员" /></label>
      <Select value={status} onValueChange={(value) => value && setStatus(value as PeopleBudgetFilter)}>
        <SelectTrigger aria-label="人员预算状态" className="people-status-trigger"><SelectValue>{status === "all" ? "全部状态" : status === "assigned" ? "已配置" : statusLabels[status]}</SelectValue></SelectTrigger>
        <SelectContent align="start" alignItemWithTrigger={false}><SelectItem value="all">全部状态</SelectItem><SelectItem value="assigned">已配置</SelectItem><SelectItem value="unallocated">未分配</SelectItem><SelectItem value="healthy">正常</SelectItem><SelectItem value="warning">预警</SelectItem><SelectItem value="exceeded">已超额</SelectItem></SelectContent>
      </Select>
      {canManage && <Button type="button" disabled={selectedCount === 0 || fetching || !bulkPeople || selectionTooLarge}
        title={selectedCount > 0 && !bulkPeople ? "请选择同一部门的人员进行批量分配"
          : selectionTooLarge ? "单次最多选择 500 人" : "批量分配"}
        onClick={() => { bulk.reset(); setBulkOpen(true) }}><Users size={14} />批量分配{selectedCount > 0 ? ` (${selectedCount.toLocaleString(getIntlLocale())})` : ""}</Button>}
    </div>
    {notice && <div className="people-budget-notice"><CheckCircle2 size={14} />{notice}<button type="button" aria-label="关闭" onClick={() => setNotice(null)}><X size={13} /></button></div>}
    {peopleError && <div className="finops-state error"><AlertTriangle size={18} /><b>人员预算加载失败</b><span>{queryError(peopleError)}</span></div>}
    {!peopleError && <div className="people-table-scroll"><ResizableGridTable className="people-table" role="table" aria-label="人员预算列表" headerSelector=".people-table-head" minWidths={[32, 180, 160, 100, 90, 90, 80, 42]} horizontalPadding={24}>
      <div className="people-table-head" role="row"><span>{canManage && <Checkbox checked={allPageSelected} indeterminate={!allPageSelected && somePageSelected} onCheckedChange={(checked) => setPageSelected(checked === true)} aria-label="选择当前页" />}</span><span className="people-name-heading"><span>人员</span></span><span className="people-data-heading"><span>模型访问</span></span><span className="people-data-heading"><span>预算</span></span><span className="people-data-heading"><span>已使用</span></span><span className="people-data-heading"><span>剩余</span></span><span className="people-status-heading"><span>状态</span></span><span /></div>
      {loading && <div className="people-table-state"><RefreshCw className="spin" size={16} />正在加载人员</div>}
      {!loading && pageItems.length === 0 && <div className="people-table-state"><UserRound size={18} />没有符合条件的人员</div>}
      {!loading && pageItems.map((item) => <div className="people-table-row" role="row" key={item.scope_id}>
        {canManage ? <><span id={`${labelId}-select-${item.scope_id}`} className="sr-only">选择</span><Checkbox checked={selectedIds.has(item.scope_id)} onCheckedChange={(checked) => togglePerson(item.scope_id, checked === true)} aria-labelledby={`${labelId}-select-${item.scope_id} ${labelId}-name-${item.scope_id}`} /></> : <span />}
        <div className="people-name-cell"><strong id={`${labelId}-name-${item.scope_id}`} data-no-localize title={item.scope_name}>{item.scope_name}</strong>{item.scope_id !== item.scope_name && <small data-no-localize>{item.scope_id}</small>}</div>
        <div className="people-model-cell">{item.model_policy_configured
          ? item.allowed_model_ids.length > 0
            ? <><strong>{models.find((model) => model.id === item.allowed_model_ids[0])
              ? <span data-no-localize title={item.allowed_model_ids.map((id) => models.find((model) => model.id === id)?.display_name ?? id).join("、")}>{models.find((model) => model.id === item.allowed_model_ids[0])!.display_name}</span>
              : "已分配模型"}</strong><small>{item.allowed_model_ids.length > 1 ? `另有 ${item.allowed_model_ids.length - 1} 个` : "长期有效"}</small></>
            : <><strong>禁止全部</strong><small>已配置策略</small></>
          : <><strong>未配置</strong><small>兼容现有权限</small></>}</div>
        <div><strong>{item.budget_mode === "usd" ? formatBudgetUsd(item.usd_limit) : item.token_limit == null ? "--" : formatFullTokens(item.token_limit)}</strong><small>{budgetLimit(item) == null ? "未分配" : `预警 ${item.warning_threshold_percent}%`}</small></div>
        <BudgetProgress item={item} />
        <div><strong>{item.budget_mode === "usd" ? budgetUsdMetric(item, "remaining_usd") : item.remaining_tokens == null ? "--" : formatFullTokens(item.remaining_tokens)}</strong><small>{item.budget_mode === "usd" ? "USD" : "Token"}</small></div>
        <div className="budget-status-cell"><span data-status={item.status}>{budgetStatusLabel(item)}</span></div>
  {canManage ? <Button type="button" variant="ghost" size="icon-sm" className="people-budget-edit-button" title="设置人员预算与模型" onClick={() => { setSelectedIds(new Set([item.scope_id])); bulk.reset(); removePerson.reset(); setBulkOpen(true) }}><Pencil size={14} /></Button> : <span />}
      </div>)}
    </ResizableGridTable></div>}
    {people.data && !loading && !peopleError && <div className="people-table-footer">
      <div><span>{`显示 ${pageStart.toLocaleString(getIntlLocale())}–${pageEnd.toLocaleString(getIntlLocale())}，共 ${total.toLocaleString(getIntlLocale())} 人`}</span>{canManage && allPageSelected && total > pageItems.length && <button type="button" onClick={() => setSelectedIds(new Set(filteredItems.map(row => row.scope_id)))}>{`选择全部 ${total.toLocaleString(getIntlLocale())} 个结果`}</button>}</div>
      <div><Button type="button" variant="outline" size="icon-sm" aria-label="上一页" disabled={offset === 0 || fetching} onClick={() => setOffset(Math.max(0, offset - limit))}><ChevronLeft size={14} /></Button><Button type="button" variant="outline" size="icon-sm" aria-label="下一页" disabled={offset + limit >= total || fetching} onClick={() => setOffset(offset + limit)}><ChevronRight size={14} /></Button></div>
    </div>}
  {canManage && bulkOpen && people.data && bulkPeople && <BulkPeopleEditor people={{ ...bulkPeople, total: filteredItems.length }} models={models} selection={useAllMatching ? "all_matching" : "ids"} selectedIds={[...selectedIds]} query="" status={status} busy={bulk.isPending || removePerson.isPending} error={bulk.error ? peopleAllocationError(bulk.error) : removePerson.error ? queryError(removePerson.error) : null} onClose={() => { if (!bulk.isPending && !removePerson.isPending) setBulkOpen(false) }} onSave={(write) => bulk.mutate({ period, write })} onRemove={(personId) => removePerson.mutate(personId)} />}
  </section>
}

const PEOPLE_ALLOCATION_CONFLICTS: Record<string, string> = {
  "User allocations would exceed the department budget": "人员额度合计超过部门可用预算",
  "The department has no remaining budget to distribute": "部门没有可分配的剩余预算",
}

function peopleAllocationError(error: unknown) {
  if (error instanceof ApiError && error.status === 409 && error.detail) {
    return PEOPLE_ALLOCATION_CONFLICTS[error.detail] ?? error.detail
  }
  return queryError(error)
}

type BudgetListLimit = 5 | 10 | 25

const budgetListLimits: BudgetListLimit[] = [5, 10, 25]

function budgetListLimitLabel(locale: LocalePreference, limit: BudgetListLimit) {
  if (locale === "en") return `Top ${limit}`
  if (locale === "ko") return `상위 ${limit}`
  if (locale === "ja") return `上位 ${limit}`
  return `前 ${limit}`
}

function budgetListCountLabel(locale: LocalePreference) {
  if (locale === "en") return "Items shown"
  if (locale === "ko") return "표시 개수"
  if (locale === "ja") return "表示件数"
  if (locale === "zh-TW") return "顯示數量"
  return "显示数量"
}

function BudgetListLimitSelect({ value, onChange, label }: { value: BudgetListLimit; onChange: (value: BudgetListLimit) => void; label: string }) {
  const { locale } = useLocale()
  return <Select value={String(value)} onValueChange={(next) => next && onChange(Number(next) as BudgetListLimit)}>
    <SelectTrigger size="sm" className="ranking-limit-trigger" aria-label={`${label} · ${budgetListCountLabel(locale)}`}><SelectValue>{budgetListLimitLabel(locale, value)}</SelectValue></SelectTrigger>
    <SelectContent align="end" alignItemWithTrigger={false}>{budgetListLimits.map((limit) => <SelectItem key={limit} value={String(limit)}>{budgetListLimitLabel(locale, limit)}</SelectItem>)}</SelectContent>
  </Select>
}

function BudgetRiskPanel({ data }: { data: TokenBudgetResponse }) {
  const [limit, setLimit] = useState<BudgetListLimit>(5)
  const risks = data.risk_items
  return <section className="finops-panel budget-risk-panel">
    <div className="finops-panel-title"><h2>预算风险</h2><div className="finops-panel-title-actions"><span className="finops-panel-title-meta">{`${data.risk_count} 个信号`}</span><BudgetListLimitSelect value={limit} onChange={setLimit} label="预算风险" /></div></div>
    {risks.length === 0
      ? <div className="budget-empty-state"><CheckCircle2 size={20} /><strong>当前无预算风险</strong><span>达到预警阈值或预计超额的范围会出现在这里。</span></div>
      : <div className="budget-risk-list">{risks.slice(0, limit).map((item) => <div key={`${item.scope_type}:${item.scope_id}`}>
          <span data-status={item.status}>{item.status === "exceeded" ? <CircleSlash2 size={14} /> : <AlertTriangle size={14} />}</span>
          <div><strong data-no-localize>{item.scope_name}</strong><small>{scopeLabels[item.scope_type]} · 已使用 {item.usage_percent ?? 0}%</small></div>
          <div className="budget-risk-forecast"><small>月底预测</small><b>{item.forecast_percent ?? 0}%</b></div>
        </div>)}</div>}
  </section>
}

function modelAccessValue(
  modelIds: string[],
  models: ManagedModel[],
  emptyLabel: string,
  recordedNames: string[] = [],
) {
  if (modelIds.length === 0) return emptyLabel
  const enabledIds = new Set(
    models.filter((model) => model.enabled).map((model) => model.id),
  )
  const isAllEnabled = enabledIds.size === modelIds.length
    && modelIds.every((modelId) => enabledIds.has(modelId))
  if (isAllEnabled) return `全部 ${modelIds.length} 个模型`
  const names = modelIds.map((modelId, index) => (
    models.find((model) => model.id === modelId)?.display_name
    ?? recordedNames[index]
    ?? modelId
  ))
  return names.length <= 2
    ? <span data-no-localize title={names.join("、")}>{names.join("、")}</span>
    : `${names.length} 个模型`
}

function BudgetHistory({ data, models }: { data: TokenBudgetResponse; models: ManagedModel[] }) {
  const [limit, setLimit] = useState<BudgetListLimit>(5)
  const history = data.history.filter((event) => (
    event.event_type !== "budget"
    || event.action !== "updated"
    || event.previous_token_limit !== event.new_token_limit
    || event.previous_budget_mode !== event.new_budget_mode
    || event.previous_usd_limit !== event.new_usd_limit
    || event.previous_warning_threshold_percent !== event.new_warning_threshold_percent
  ))
  return <section className="finops-panel budget-history-panel">
    <div className="finops-panel-title"><h2>预算与模型变更</h2><div className="finops-panel-title-actions"><span className="finops-panel-title-meta">最近 {history.length} 条</span><BudgetListLimitSelect value={limit} onChange={setLimit} label="预算与模型变更" /></div></div>
    {history.length === 0
      ? <div className="budget-empty-state"><CalendarDays size={20} /><strong>本月暂无变更</strong><span>预算和模型访问调整会记录在这里。</span></div>
      : <div className="budget-history-list">{history.slice(0, limit).map((event) => {
          if (event.event_type === "enforcement") {
            const label = (mode: EnforcementMode | null) =>
              mode === "block" ? "拦截" : mode === "audit" ? "仅告警" : "未配置"
            return <div key={event.id}>
              <span data-action={`enforcement_${event.new_mode}`}>{label(event.new_mode)}</span>
              <div><strong data-no-localize>{event.department_name}</strong><small>拦截开关{" · "}<span data-no-localize>{event.changed_by}</span></small></div>
              <p>{label(event.previous_mode)} → {label(event.new_mode)}</p>
              <time>{formatDateTime(event.changed_at)}</time>
            </div>
          }
          if (event.event_type === "model_access") {
            const previous = modelAccessValue(event.previous_model_ids, models, "0 个模型", event.previous_model_names)
            const next = modelAccessValue(event.new_model_ids, models, "禁止全部", event.new_model_names)
            const nameTransition = typeof previous !== "string" && typeof next !== "string"
              ? `${previous.props.title} → ${next.props.title}` : null
            return <div key={event.id}>
              <span data-action="model_access">模型</span>
              <div><strong data-no-localize>{event.user_name}</strong><small>模型访问{" · "}<span data-no-localize>{event.changed_by}</span></small></div>
              {nameTransition
                ? <p key="model-names" data-no-localize title={nameTransition}>{previous} → {next}</p>
                : <p key="model-access-summary" title="模型访问">{previous} → {next}</p>}
              <time>{formatDateTime(event.changed_at)}</time>
            </div>
          }
          const tokenChanged = event.previous_token_limit !== event.new_token_limit
            || event.previous_budget_mode !== event.new_budget_mode
            || event.previous_usd_limit !== event.new_usd_limit
          const thresholdChanged = event.previous_warning_threshold_percent !== event.new_warning_threshold_percent
          const previousAmount = event.previous_budget_mode === "usd"
            ? formatBudgetUsd(event.previous_usd_limit)
            : event.previous_token_limit == null ? "未分配" : formatFullTokens(event.previous_token_limit)
          const nextAmount = event.new_budget_mode === "usd"
            ? formatBudgetUsd(event.new_usd_limit)
            : event.new_token_limit == null ? "未分配" : formatFullTokens(event.new_token_limit)
          return <div key={event.id}>
            <span data-action={event.action}>{event.new_budget_mode === "usd" || (event.action === "removed" && event.previous_budget_mode === "usd") ? "USD" : "Token"}</span>
            <div><strong data-no-localize>{event.scope_name}</strong><small>{scopeLabels[event.scope_type]} · <span data-no-localize>{event.changed_by}</span></small></div>
            <p>{(tokenChanged || event.action !== "updated") && (event.action === "removed"
              ? `${previousAmount} → 未分配`
              : `${previousAmount} → ${nextAmount}`)}
              {event.action === "updated" && thresholdChanged && <>{tokenChanged && " · "}<span>预警阈值</span> {event.previous_warning_threshold_percent}% → {event.new_warning_threshold_percent}%</>}</p>
            <time>{formatDateTime(event.changed_at)}</time>
          </div>
        })}</div>}
  </section>
}

export function BudgetManagementPage({ onToggleSidebar }: { onToggleSidebar: () => void }) {
  const queryClient = useQueryClient()
  const { user } = useAuth()
  const { locale } = useLocale()
  const canManage = user?.role === "owner"
  const [period, setPeriod] = useState(() => new URLSearchParams(location.search).get("budget_period") ?? currentPeriod())
  const [editing, setEditing] = useState<TokenBudgetItem | null>(null)
  const [enforcementTarget, setEnforcementTarget] = useState<{ departmentId: string; mode: EnforcementMode } | null>(null)
  const [hideArchived, setHideArchived] = useState(true)
  const [selectedScope, setSelectedScope] = useState<BudgetDirectoryScope | null>(null)
  const [teamId, setTeamId] = useState<string | null>(null)
  const periodBounds = useMemo(() => periodBoundsFor(currentPeriod()), [])
  const query = useQuery(finopsQueries.budgets(period))
  const registry = useQuery(finopsQueries.registry())
  const capabilities = useQuery({
    queryKey: ["directory", "capabilities", user?.id, user?.directory_scope_key],
    queryFn: directoryApi.capabilities,
  })
  const directory = useQuery({
    queryKey: ["directory", "budget-navigation", user?.id, user?.directory_scope_key,
      capabilities.data?.can_read],
    enabled: Boolean(capabilities.data),
    queryFn: async (): Promise<BudgetDirectory> => {
      if (!capabilities.data?.can_read) {
        const current = await dataSource.entities()
        return {
          organizations: current.organizations.map(row => ({
            ...row, code: row.id, description: "", contact_email: null, status: "active", revision: 1,
          })),
          units: current.departments.map(row => ({
            ...row, code: row.id, description: "", organization_id: row.parent_id ?? "",
            kind: "department", parent_unit_id: null, status: "active", revision: 1,
          })),
        }
      }
      const organizations = await directoryApi.organizations()
      const units: DirectoryUnit[] = []
      for (let start = 0; start < organizations.length; start += 4) {
        const group = await Promise.all(organizations.slice(start, start + 4).map(row => directoryApi.units(row.id)))
        units.push(...group.flat())
      }
      return { organizations, units }
    },
  })
  const save = useMutation({
    mutationFn: ({ item, value }: { item: TokenBudgetItem; value: TokenBudgetWrite }) =>
      dataSource.saveBudget(period, item.scope_type, item.scope_id, value),
    onSuccess: async (data) => {
      queryClient.setQueryData(finopsKeys.budgets(period), data)
      const peopleKey = ["finops", "budgets", "people", period]
      await queryClient.cancelQueries({ queryKey: peopleKey })
      await queryClient.invalidateQueries({ queryKey: peopleKey })
      setEditing(null)
    },
  })
  const remove = useMutation({
    mutationFn: (item: TokenBudgetItem) =>
      dataSource.deleteBudget(period, item.scope_type, item.scope_id),
    onSuccess: (data) => {
      queryClient.setQueryData(finopsKeys.budgets(period), data)
      setEditing(null)
    },
  })
  const enforcement = useMutation({
    mutationFn: ({ departmentId, mode }: { departmentId: string; mode: EnforcementMode }) =>
      dataSource.saveDepartmentEnforcement(period, departmentId, mode),
    onSuccess: (data) => { queryClient.setQueryData(finopsKeys.budgets(period), data) },
  })
  const busy = save.isPending || remove.isPending
  const mutationError = save.error ?? remove.error ?? enforcement.error
  const refreshBudgets = () => {
    if (!query.isFetching && !busy) {
      void queryClient.refetchQueries({ queryKey: ["finops", "budgets"], type: "active" })
      void directory.refetch()
      void queryClient.invalidateQueries({ queryKey: ["directory", "budget-team-members"] })
    }
  }
  const changePeriod = (value: string) => {
    if (!value) return
    setPeriod(value)
    setEditing(null)
    save.reset()
    remove.reset()
  }
  const visibleItems = useMemo(() => budgetDirectoryItems(
    query.data?.items ?? [], directory.data ?? { organizations: [], units: [] }, hideArchived, locale,
  ), [query.data, directory.data, hideArchived, locale])
  const firstOrganization = visibleItems.find(row => row.scope_type === "organization")
  const navigationContext = budgetNavigationContext(
    directory.data ?? { organizations: [], units: [] }, new URLSearchParams(location.search),
  )
  const requestedScope = selectedScope ?? navigationContext.scope
  const activeScope = requestedScope && visibleItems.some(row =>
    row.scope_type === requestedScope.type && row.scope_id === requestedScope.id)
    ? requestedScope : firstOrganization ? { type: "organization" as const, id: firstOrganization.scope_id } : null
  const departments = activeScope ? budgetScopeDepartments(query.data?.items ?? [], activeScope) : []
  const teams = activeScope && directory.data ? budgetScopeTeams(directory.data, activeScope, hideArchived, locale) : []
  const requestedTeamId = teamId ?? navigationContext.teamId
  const activeTeamId = teams.some(row => row.id === requestedTeamId) ? requestedTeamId : ""
  const selectedItem = query.data?.items.find(row =>
    row.scope_type === activeScope?.type && row.scope_id === activeScope?.id)
  const selectedName = selectedItem?.scope_name ?? ""
  const scopeOrganizationId = activeScope?.type === "organization" ? activeScope.id : selectedItem?.parent_scope_id
  const scopeUnitId = activeTeamId || (activeScope?.type === "department" ? activeScope.id : undefined)
  const selectScope = (scope: BudgetDirectoryScope) => { setSelectedScope(scope); setTeamId("") }
  useEffect(() => {
    const restore = () => {
      setSelectedScope(null)
      setTeamId(null)
      setPeriod(new URLSearchParams(location.search).get("budget_period") ?? currentPeriod())
    }
    window.addEventListener("popstate", restore)
    return () => window.removeEventListener("popstate", restore)
  }, [])
  useEffect(() => {
    if (!directory.data || !scopeOrganizationId) return
    const url = organizationPageUrl(location.href, {
      page: "budgets", organizationId: scopeOrganizationId, unitId: scopeUnitId, period,
    })
    if (url.href !== location.href) {
      history.replaceState(null, "", url)
      window.dispatchEvent(new Event(FINOPS_NAVIGATE_EVENT))
    }
  }, [directory.data, scopeOrganizationId, scopeUnitId, period])
  useEffect(() => {
    if (teamId && !activeTeamId) setTeamId("")
    if (selectedScope && activeScope &&
      (selectedScope.id !== activeScope.id || selectedScope.type !== activeScope.type)) setSelectedScope(activeScope)
  }, [teamId, activeTeamId, selectedScope, activeScope?.id, activeScope?.type])
  const enabledModels = registry.data?.models.filter((model) => model.enabled) ?? []
  // The badge used to read "soft budget, alerts only" unconditionally. That stopped being
  // true the moment enforcement became a per-department mode: a department set to Block has
  // its over-allowance people refused, so a static claim contradicted the very column that
  // sits under it. It now reports the real, mixed state instead.
  const enforcementRows = query.data?.enforcement ?? []
  const blocking = enforcementRows.filter((row) => row.mode === "block").length
  const enforcementLabel = blocking === 0
    ? "软预算 · 仅告警"
    : blocking === enforcementRows.length
      ? "硬预算 · 超额拦截"
      : `${blocking}/${enforcementRows.length} 个部门拦截`
  const managePeople = (departmentId: string) => {
    selectScope({ type: "department", id: departmentId })
    requestAnimationFrame(() => document.querySelector(".people-budget-panel")?.scrollIntoView({ behavior: "smooth", block: "start" }))
  }
  return <div className="finops-workspace budget-workspace">
    <header className="finops-header">
      <div><Button variant="ghost" size="icon-sm" className="finops-sidebar-trigger" aria-label="切换导航栏" title="切换导航栏" onClick={onToggleSidebar}><PanelLeft size={16} /></Button><span className="finops-header-icon"><WalletCards size={17} /></span><h1>预算管理</h1></div>
      <Button variant="ghost" size="icon-sm" className="finops-header-refresh" aria-label="刷新预算数据" title="刷新预算数据" disabled={query.isFetching || busy} onClick={refreshBudgets}><RefreshCw className={query.isFetching ? "spin" : undefined} size={15} /></Button>
    </header>
    <div className="finops-filterbar budget-filterbar">
      <div className="budget-period-control"><CalendarDays size={14} /><MonthPicker value={period} min={periodBounds.min} max={periodBounds.max} onChange={changePeriod} label="预算周期" ariaLabel="预算周期" /></div>
      {query.data && <span className="budget-mode-badge" data-blocking={blocking > 0 || undefined}>{enforcementLabel}</span>}
    </div>
    <div className="finops-scroll-region">
      <div className="finops-content budget-content">
        {query.isLoading && <div className="finops-state"><RefreshCw className="spin" size={18} />正在加载预算</div>}
        {query.error && <div className="finops-state error"><AlertTriangle size={18} /><b>预算接口不可用</b><span>{queryError(query.error)}</span></div>}
        {query.data && <>
          <BudgetKpis data={query.data} scope={selectedItem} />
          {(directory.error || capabilities.error) && <div className="finops-state error"><AlertTriangle size={18} /><b>预算目录加载失败</b><span>{queryError(directory.error || capabilities.error)}</span></div>}
          {directory.isPending && !capabilities.error && <div className="finops-state"><RefreshCw className="spin" size={18} />正在加载组织目录</div>}
          {directory.data && <BudgetTable
            directory={directory.data}
            hideArchived={hideArchived}
            onHideArchivedChange={setHideArchived}
            scope={activeScope}
            onSelectScope={selectScope}
            items={query.data.items}
            canManage={canManage}
            onEdit={(item) => { save.reset(); remove.reset(); setEditing(item) }}
            onManagePeople={managePeople}
            enforcement={query.data.enforcement}
            enforcementBusy={enforcement.isPending}
            onToggleEnforcement={(departmentId, mode) => setEnforcementTarget({ departmentId, mode })}
          />}
          {activeScope && directory.data && <PeopleBudgetWorkspace
            key={`${period}:${activeScope.type}:${activeScope.id}:${activeTeamId}`}
            period={period} canManage={canManage} departments={departments} models={enabledModels}
            scope={activeScope} scopeName={selectedName} teams={teams} teamId={activeTeamId} onTeamChange={setTeamId} />}
          <div className="budget-secondary-grid">
            <BudgetRiskPanel data={query.data} />
            <BudgetHistory data={query.data} models={registry.data?.models ?? []} />
          </div>
        </>}
      </div>
    </div>
    {canManage && editing && query.data && <BudgetEditor
      key={`${period}:${editing.scope_type}:${editing.scope_id}`}
      item={editing}
      items={query.data.items}
      period={period}
      busy={busy}
      saving={save.isPending}
      error={mutationError ? queryError(mutationError) : null}
      onClose={() => { if (!busy) setEditing(null) }}
      onSave={(value) => save.mutate({ item: editing, value })}
      onDelete={() => remove.mutate(editing)}
    />}
    {enforcementTarget && <AlertDialog open onOpenChange={(open) => { if (!open) setEnforcementTarget(null) }}>
      <AlertDialogContent className="model-delete-dialog">
        <div className="model-delete-body">
          <AlertDialogTitle>{enforcementTarget.mode === "block" ? "开启超额拦截？" : "关闭超额拦截？"}</AlertDialogTitle>
          <AlertDialogDescription><b data-no-localize>{departments.find((item) => item.scope_id === enforcementTarget.departmentId)?.scope_name}</b> · <span>{enforcementTarget.mode === "block" ? "拦截中：额度用尽的人员会被网关拒绝" : "仅告警：完整记账，不拦截"}</span></AlertDialogDescription>
        </div>
        <AlertDialogFooter className="model-delete-footer">
          <AlertDialogCancel>取消</AlertDialogCancel>
          <AlertDialogAction variant={enforcementTarget.mode === "block" ? "destructive" : "default"} onClick={() => { enforcement.mutate(enforcementTarget); setEnforcementTarget(null) }}>{enforcementTarget.mode === "block" ? "开启拦截" : "关闭拦截"}</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>}
  </div>
}
