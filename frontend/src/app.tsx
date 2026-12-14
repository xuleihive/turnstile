import { type CSSProperties, type ReactElement, useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Tooltip as NavTooltip } from "@base-ui/react/tooltip";
import {
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  Activity,
  AlertTriangle,
  AppWindow,
  ArrowDownRight,
  ArrowUpRight,
  Bot,
  Building2,
  ChartColumnIncreasing,
  ChartPie,
  CalendarDays,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  CircleDollarSign,
  Cpu,
  Download,
  FileSpreadsheet,
  FolderTree,
  History,
  KeyRound,
  LayoutDashboard,
  List,
  LineChart,
  Network,
  PanelLeft,
  PanelLeftClose,
  Plus,
  Search,
  Settings,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  SquarePen,
  UserRoundX,
  UsersRound,
  WalletCards,
  Workflow,
  X,
  Zap, LogOut,} from "lucide-react";
import { TurnstileMark } from "./components/turnstile-logo";
import { ApimLogo, CopilotLogo } from "./components/brand-logos";
import { confirmDirectoryLeave, FINOPS_NAVIGATE_EVENT } from "./lib/navigation";
import { useAuth } from "./providers/auth-provider";
import { dataSource, type UsageWindowRange } from "./data-sources/apim/api";
import type { AuthUser } from "./api/auth";
import { canAccessMenu, hasMenuPermission } from "./lib/menu-access";
import { userSettingsApi } from "./api/user-settings";
import {
  finopsQueries,
  finopsKeys,
} from "./data-sources/apim/queries";
import { AssistantPanel } from "./components/assistant/assistant-panel";
import { AssistantPage } from "./pages/assistant-page";
import { ReportCenterPage } from "./pages/report-center-page";
import { Button } from "./components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "./components/ui/dropdown-menu";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "./components/ui/select";
import { SearchCommand } from "./components/search-command";
import {
  apimPages,
  defaultApimFilters,
  normalizeApimPage,
  prefetchApimPage,
  renderApimPage,
} from "./data-sources/apim/source";
import type { FinOpsScope } from "./data-sources/apim/pages/dashboard-page";
import {
  githubCopilotOwnsPage,
  githubCopilotPages,
  normalizeGithubCopilotPage,
  prefetchGithubCopilotPage,
  renderGithubCopilotPage,
} from "./data-sources/github-copilot/source";
import { useIsMobile } from "./hooks/use-mobile";
import { getIntlLocale } from "./locales/index";
import { ModelManagementPage } from "./pages/model-management-page";
import { ModelRouterPage } from "./pages/model-router-page";
import { ApimNativeRoutesPage } from "./pages/apim-native-routes-page";
import { GatewayReleasesPage } from "./pages/gateway-releases-page";
import { ApplicationsPage } from "./pages/applications-page";
import { nativeRouteManagedModels } from "./components/model-management/apim-native-route-eligibility";
import { SettingsPage } from "./pages/settings-page";
import { UserSettingsPage } from "./pages/user-settings-page";
import { MyUsagePage } from "./pages/my-usage-page";
import { ClientDownloadsPage } from "./pages/client-downloads-page";
import { OrganizationManagementPage } from "./pages/organization-management-page";
import { PermissionManagementPage } from "./pages/permission-management-page";
import { directoryApi } from "./data-sources/apim/api/organization-management";
import type {
  AuditFinding,
  AuditStatus,
  MetricTotals,
  OptimizationEvent,
  RunDetail,
  UsageFilters,
} from "./data-sources/apim/types";

type Page =
  | "settings"
  | "organization-management"
  | "permission-management"
  | "user-settings"
  | "my-usage"
  | "client-downloads"
  | "models"
  | "model-router"
  | "apim-native-routes"
  | "gateway-releases"
  | "applications"
  | "budgets"
  | "assistant"
  | "pinned-report"
  | "finops-overview"
  | "finops-analytics"
  | "finops-trends"
  | "finops-governance"
  | "finops-requests"
  | "finops-invoke"
  | "copilot-cost-centers"
  | "copilot-unassigned-users"
  | "copilot-enterprise-teams"
  | "copilot-requests";
type DataSource = "apim" | "github-copilot";

function normalizePageForSource(source: DataSource, page: Page): Page {
  if (page === "user-settings") return page;
  if (page === "my-usage") return page;
  if (page === "client-downloads") return page;
  if (page === "permission-management") return page;
  return (source === "github-copilot"
    ? normalizeGithubCopilotPage(page)
    : normalizeApimPage(page)) as Page;
}

function normalizePageForAccess(source: DataSource, page: Page, user: AuthUser | null): Page {
  const normalized = normalizePageForSource(source, page);
  if (canAccessMenu(user, normalized)) return normalized;
  return source === "apim" && canAccessMenu(user, "finops-invoke") ? "finops-invoke" : "user-settings";
}

const DATA_SOURCE_STORAGE_KEY = "turnstile_data_source";

function dataSourceFromStorage(): DataSource {
  const queryValue = new URLSearchParams(window.location.search).get("source");
  if (queryValue === "github-copilot") return "github-copilot";
  if (queryValue === "apim") return "apim";
  return localStorage.getItem(DATA_SOURCE_STORAGE_KEY) === "github-copilot"
    ? "github-copilot"
    : "apim";
}
const pageIds: Page[] = [
  "settings",
  "organization-management",
  "permission-management",
  "user-settings",
  "my-usage",
  "client-downloads",
  "models",
  "model-router",
  "apim-native-routes",
  "gateway-releases",
  "applications",
  "budgets",
  "assistant",
  "pinned-report",
  "finops-overview",
  "finops-analytics",
  "finops-trends",
  "finops-governance",
  "finops-requests",
  "finops-invoke",
  "copilot-cost-centers",
  "copilot-unassigned-users",
  "copilot-enterprise-teams",
  "copilot-requests",
];
function pageFromUrl(): Page {
  const value = new URLSearchParams(window.location.search).get("page");
  // TODO: 疑似废弃补丁，待确认：仅在旧 page 参数不再出现在受支持书签或入口后删除。
  const legacy: Record<string, Page> = {
    overview: "finops-overview",
    trends: "finops-trends",
    runs: "finops-requests",
    audit: "finops-governance",
    optimization: "finops-analytics",
    // The department/project page was merged into model usage, which now carries its
    // cross-tabs as a dimension. Existing bookmarks land there instead of on the default.
    "finops-breakdown": "finops-analytics",
  };
  const resolved = legacy[value ?? ""] ?? value;
  return resolved && pageIds.includes(resolved as Page)
    ? (resolved as Page)
    : "finops-overview";
}

const SIDEBAR_WIDTH_DEFAULT = 256;
const SIDEBAR_COLLAPSED_WIDTH = 64;
const SIDEBAR_WIDTH_MIN = 200;
const SIDEBAR_WIDTH_MAX = 360;
const SIDEBAR_COOKIE_NAME = "sidebar_state";
const SIDEBAR_COOKIE_MAX_AGE = 60 * 60 * 24 * 7;
const SIDEBAR_WIDTH_STORAGE_KEY = "sidebar_width";

function SidebarHint({ label, enabled, children }: {
  label: string;
  enabled: boolean;
  children: ReactElement;
}) {
  if (!enabled) return children;
  return <NavTooltip.Root>
      <NavTooltip.Trigger render={children} />
      <NavTooltip.Portal>
        <NavTooltip.Positioner side="right" sideOffset={10} className="sidebar-tooltip-positioner">
          <NavTooltip.Popup role="tooltip" className="sidebar-tooltip-popup">{label}</NavTooltip.Popup>
        </NavTooltip.Positioner>
      </NavTooltip.Portal>
    </NavTooltip.Root>;
}

function clampSidebarWidth(width: number) {
  return Math.max(SIDEBAR_WIDTH_MIN, Math.min(SIDEBAR_WIDTH_MAX, width));
}

function sidebarOpenFromCookie() {
  const value = document.cookie
    .split("; ")
    .find((entry) => entry.startsWith(`${SIDEBAR_COOKIE_NAME}=`))
    ?.split("=")[1];
  return value !== "false";
}

function sidebarWidthFromStorage() {
  const stored = localStorage.getItem(SIDEBAR_WIDTH_STORAGE_KEY);
  if (!stored) return SIDEBAR_WIDTH_DEFAULT;
  const parsed = Number(stored);
  return Number.isFinite(parsed)
    ? clampSidebarWidth(parsed)
    : SIDEBAR_WIDTH_DEFAULT;
}
const formatNumber = (value: number) => new Intl.NumberFormat(getIntlLocale(), {
  notation: "compact",
  maximumFractionDigits: 1,
}).format(value);
const formatPercent = (value: number | null) =>
  value == null ? "--" : `${value > 0 ? "+" : ""}${value.toFixed(1)}%`;

function Card({
  children,
  className = "",
}: {
  children: React.ReactNode;
  className?: string;
}) {
  return <section className={`card ${className}`}>{children}</section>;
}

function CardHeader({
  title,
  meta,
  action,
}: {
  title: string;
  meta?: string;
  action?: React.ReactNode;
}) {
  return (
    <div className="card-header">
      <div>
        <h2>{title}</h2>
        {meta && <p>{meta}</p>}
      </div>
      {action}
    </div>
  );
}

function MetricCard({
  label,
  value,
  detail,
  change,
  icon: Icon,
}: {
  label: string;
  value: string;
  detail: string;
  change: number;
  icon: typeof Activity;
}) {
  const improved = change < 0;
  return (
    <Card className="metric-card">
      <div className="metric-top">
        <span className="metric-icon">
          <Icon size={17} />
        </span>
        <span className={`delta ${improved ? "good" : "bad"}`}>
          {improved ? <ArrowDownRight size={14} /> : <ArrowUpRight size={14} />}
          {Math.abs(change)}%
        </span>
      </div>
      <p className="metric-label">{label}</p>
      <strong className="metric-value">{value}</strong>
      <p className="metric-detail">{detail}</p>
    </Card>
  );
}

function Segment<T extends string>({
  values,
  value,
  onChange,
}: {
  values: Array<{ value: T; label: string }>;
  value: T;
  onChange: (value: T) => void;
}) {
  return (
    <div className="segment">
      {values.map((item) => (
        <button
          key={item.value}
          className={value === item.value ? "active" : ""}
          onClick={() => onChange(item.value)}
        >
          {item.label}
        </button>
      ))}
    </div>
  );
}

const tooltipStyle = {
  border: "1px solid var(--border)",
  borderRadius: 8,
  background: "var(--popover)",
  color: "var(--foreground)",
  fontSize: 12,
};

function TrendsPage() {
  type TrendDimension =
    | "organization"
    | "department"
    | "project"
    | "agent"
    | "user"
    | "model"
    | "runtime"
    | "workflow"
    | "team";
  type TrendMetric = "et" | "total_tokens" | "calls";
  const [group, setGroup] = useState<TrendDimension>("project");
  const [metric, setMetric] = useState<TrendMetric>("et");
  const { data } = useQuery({
    queryKey: ["trends", group, metric],
    queryFn: () => dataSource.trends(group, metric),
  });
  if (!data) return <Loading />;
  const seriesKeys = [
    ...new Set(
      data.flatMap((row) => Object.keys(row).filter((key) => key !== "day")),
    ),
  ];
  const metricLabel =
    metric === "et"
      ? "ET 成本"
      : metric === "total_tokens"
        ? "Token"
        : "调用次数";
  return (
    <div className="page-grid">
      <Card className="span-3">
        <CardHeader
          title={`${metricLabel}时间趋势`}
          meta="按业务与模型维度聚合 Token、调用和成本"
          action={
            <div className="trend-controls">
              <div className="dimension-picker">
                <span>指标</span>
                <Select value={metric} onValueChange={(value) => value && setMetric(value as TrendMetric)}>
                  <SelectTrigger className="dimension-select-trigger" aria-label="指标"><SelectValue>{metric === "et" ? "ET 成本" : metric === "total_tokens" ? "Token" : "调用次数"}</SelectValue></SelectTrigger>
                  <SelectContent align="start" alignItemWithTrigger={false}>
                    <SelectItem value="et">ET 成本</SelectItem>
                    <SelectItem value="total_tokens">Token</SelectItem>
                    <SelectItem value="calls">调用次数</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div className="dimension-picker">
                <span>统计维度</span>
                <Select value={group} onValueChange={(value) => value && setGroup(value as TrendDimension)}>
                  <SelectTrigger className="dimension-select-trigger" aria-label="统计维度"><SelectValue>{group === "project" ? "按项目" : group === "agent" ? "按智能体" : group === "model" ? "按模型" : group === "department" ? "按部门" : group === "user" ? "按用户" : group === "organization" ? "按组织" : group === "runtime" ? "按运行时" : group === "workflow" ? "按 Workflow" : "按团队"}</SelectValue></SelectTrigger>
                  <SelectContent align="start" alignItemWithTrigger={false}>
                    <SelectItem value="project">按项目</SelectItem>
                    <SelectItem value="agent">按智能体</SelectItem>
                    <SelectItem value="model">按模型</SelectItem>
                    <SelectItem value="department">按部门</SelectItem>
                    <SelectItem value="user">按用户</SelectItem>
                    <SelectItem value="organization">按组织</SelectItem>
                    <SelectItem value="runtime">按运行时</SelectItem>
                    <SelectItem value="workflow">按 Workflow</SelectItem>
                    <SelectItem value="team">按团队</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>
          }
        />
        <div className="chart-wrap chart-tall">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={data}>
              <CartesianGrid vertical={false} stroke="var(--border)" />
              <XAxis
                dataKey="day"
                tick={{ fill: "var(--muted-foreground)" }}
                axisLine={false}
                tickLine={false}
              />
              <YAxis
                tickFormatter={formatNumber}
                tick={{ fill: "var(--muted-foreground)" }}
                axisLine={false}
                tickLine={false}
              />
              <Tooltip
                contentStyle={tooltipStyle}
                formatter={(value) => formatNumber(Number(value))}
              />
              <Legend />
              {seriesKeys.map((key, index) => (
                <Bar
                  key={key}
                  dataKey={key}
                  stackId="metric"
                  fill={`var(--chart-${(index % 5) + 1})`}
                  radius={index === seriesKeys.length - 1 ? [3, 3, 0, 0] : 0}
                />
              ))}
            </BarChart>
          </ResponsiveContainer>
        </div>
      </Card>
      <Card className="span-2">
        <CardHeader title="维度洞察" meta="当前筛选区间" />
        <div className="insight-list">
          <div>
            <span className="rank">01</span>
            <div>
              <b>commerce-platform</b>
              <p>ET 占比最高，异常 run 拉高近 3 日均值</p>
            </div>
            <strong>42.8%</strong>
          </div>
          <div>
            <span className="rank">02</span>
            <div>
              <b>developer-experience</b>
              <p>缓存利用率最高，输出 token 保持稳定</p>
            </div>
            <strong>31.4%</strong>
          </div>
          <div>
            <span className="rank">03</span>
            <div>
              <b>unattributed</b>
              <p>连续 8 日下降，仍需补齐 CI 服务账号</p>
            </div>
            <strong>7.8%</strong>
          </div>
        </div>
      </Card>
      <Card>
        <CardHeader title="模型结构" meta="ET 贡献" />
        <div className="model-bars">
          {[
            ["Claude Sonnet 4", 46],
            ["GPT-4.1 mini", 31],
            ["GPT-4.1", 15],
            ["其他", 8],
          ].map(([label, percent]) => (
            <div key={label}>
              <span>{label}</span>
              <b>{percent}%</b>
              <i>
                <em style={{ width: `${percent}%` }} />
              </i>
            </div>
          ))}
        </div>
      </Card>
    </div>
  );
}

function RunsPage() {
  const { data } = useQuery({ queryKey: ["runs"], queryFn: dataSource.runs });
  const [selected, setSelected] = useState(1);
  if (!data) return <Loading />;
  const run = data[selected] ?? data[0];
  const maxTokens = Math.max(
    ...run.turns.map(
      (turn) => turn.input_tokens + turn.cached_tokens + turn.output_tokens,
    ),
  );
  return (
    <div className="runs-layout">
      <Card className="run-list">
        <CardHeader title="近期 Runs" meta="选择任务查看逐轮瀑布" />
        {data.map((item, index) => (
          <button
            key={item.run_id}
            className={`run-option ${index === selected ? "selected" : ""}`}
            onClick={() => setSelected(index)}
          >
            <span
              className={`run-state ${item.turn_count > 10 ? "critical" : "healthy"}`}
            >
              <Activity size={15} />
            </span>
            <span>
              <b>{item.workflow}</b>
              <small>{item.run_id}</small>
            </span>
            <em>{item.turn_count} 轮</em>
          </button>
        ))}
      </Card>
      <div className="run-main">
        <Card>
          <div className="run-summary">
            <div>
              <span
                className={`severity-pill ${run.turn_count > 10 ? "critical" : "healthy"}`}
              >
                {run.turn_count > 10 ? "异常循环" : "运行正常"}
              </span>
              <h2>{run.workflow}</h2>
              <p>
                {run.run_id} · {run.agent} · {run.models.join(", ")}
              </p>
            </div>
            <div className="run-kpis">
              <span>
                <b>{run.turn_count}</b>轮次
              </span>
              <span>
                <b>{formatNumber(run.totals.et)}</b>ET
              </span>
              <span>
                <b>{(run.latency_ms / 1000).toFixed(1)}s</b>耗时
              </span>
            </div>
          </div>
        </Card>
        <Card>
          <CardHeader
            title="轮次瀑布"
            meta="每轮 input / cache / output 与端到端耗时"
          />
          <div className="waterfall-legend">
            <span>
              <i className="input" />
              Input
            </span>
            <span>
              <i className="cache" />
              Cache
            </span>
            <span>
              <i className="output" />
              Output
            </span>
            <span className="latency-legend">右侧为耗时</span>
          </div>
          <div className="waterfall">
            {run.turns.map((turn) => (
              <div
                className={`turn-row ${turn.estimated ? "estimated-row" : ""}`}
                key={turn.usage_id}
              >
                <span className="turn-index">
                  {String(turn.turn_index).padStart(2, "0")}
                </span>
                <div
                  className="turn-bar"
                  style={{
                    width: `${Math.max(18, ((turn.input_tokens + turn.cached_tokens + turn.output_tokens) / maxTokens) * 100)}%`,
                  }}
                >
                  <i className="input" style={{ flex: turn.input_tokens }} />
                  <i className="cache" style={{ flex: turn.cached_tokens }} />
                  <i className="output" style={{ flex: turn.output_tokens }} />
                </div>
                <span className="turn-tokens">
                  {formatNumber(
                    turn.input_tokens + turn.cached_tokens + turn.output_tokens,
                  )}
                </span>
                <span className="turn-latency">
                  {(turn.latency_ms / 1000).toFixed(1)}s
                </span>
                {turn.estimated && <span className="estimate-tag">估算</span>}
              </div>
            ))}
          </div>
        </Card>
      </div>
    </div>
  );
}

function StatusBadge({ status }: { status: AuditStatus }) {
  const labels: Record<AuditStatus, string> = {
    new: "新建",
    acknowledged: "已确认",
    resolved: "已修复",
    ignored: "已忽略",
  };
  return <span className={`status-badge ${status}`}>{labels[status]}</span>;
}

function AuditPage() {
  const client = useQueryClient();
  const { data } = useQuery({
    queryKey: ["findings"],
    queryFn: dataSource.findings,
  });
  const mutation = useMutation({
    mutationFn: ({ id, status }: { id: string; status: AuditStatus }) =>
      dataSource.updateFinding(id, status),
    onSuccess: () => client.invalidateQueries({ queryKey: ["findings"] }),
  });
  if (!data) return <Loading />;
  return (
    <div className="page-grid">
      <div className="metric-grid span-3">
        <Card className="audit-stat">
          <strong>{data.filter((item) => item.status === "new").length}</strong>
          <span>待处理</span>
        </Card>
        <Card className="audit-stat">
          <strong>
            {data.filter((item) => item.severity === "critical").length}
          </strong>
          <span>严重异常</span>
        </Card>
        <Card className="audit-stat">
          <strong>92%</strong>
          <span>24h 内确认</span>
        </Card>
        <Card className="audit-stat">
          <strong>09:00</strong>
          <span>每日送达</span>
        </Card>
      </div>
      <Card className="span-3">
        <CardHeader
          title="异常审计"
          meta="规则逻辑留待 FR-4，当前支持查看与状态流转"
        />
        <div className="finding-list">
          {data.map((finding) => (
            <FindingRow
              key={finding.id}
              finding={finding}
              onStatus={(status) => mutation.mutate({ id: finding.id, status })}
            />
          ))}
        </div>
      </Card>
    </div>
  );
}

function FindingRow({
  finding,
  onStatus,
}: {
  finding: AuditFinding;
  onStatus: (status: AuditStatus) => void;
}) {
  return (
    <article className="finding-row">
      <span className={`finding-icon ${finding.severity}`}>
        <AlertTriangle size={17} />
      </span>
      <div className="finding-body">
        <div>
          <b>{finding.workflow}</b>
          <span className={`severity-text ${finding.severity}`}>
            {finding.severity}
          </span>
        </div>
        <h3>{finding.rule_id}</h3>
        <p>
          {Object.entries(finding.evidence)
            .map(([key, value]) => `${key}: ${value}`)
            .join(" · ")}
        </p>
        {finding.suggestion && <small>{finding.suggestion}</small>}
      </div>
      <div className="finding-actions">
        <StatusBadge status={finding.status} />
        <Select value={finding.status} onValueChange={(value) => value && onStatus(value as AuditStatus)}>
          <SelectTrigger className="finding-status-select" aria-label="更新审计状态"><SelectValue>{finding.status === "new" ? "新建" : finding.status === "acknowledged" ? "确认" : finding.status === "resolved" ? "已修复" : "忽略"}</SelectValue></SelectTrigger>
          <SelectContent align="end" alignItemWithTrigger={false}>
            <SelectItem value="new">新建</SelectItem>
            <SelectItem value="acknowledged">确认</SelectItem>
            <SelectItem value="resolved">已修复</SelectItem>
            <SelectItem value="ignored">忽略</SelectItem>
          </SelectContent>
        </Select>
      </div>
    </article>
  );
}

function OptimizationPage() {
  const client = useQueryClient();
  const { data } = useQuery({
    queryKey: ["optimizations"],
    queryFn: dataSource.optimizations,
  });
  const [events, setEvents] = useState<OptimizationEvent[]>([]);
  const [open, setOpen] = useState(false);
  const mutation = useMutation({
    mutationFn: dataSource.createOptimization,
    onSuccess: (created) => {
      setEvents((current) => [created, ...current]);
      client.invalidateQueries({ queryKey: ["optimizations"] });
      setOpen(false);
    },
  });
  if (!data) return <Loading />;
  const all = [
    ...new Map([...events, ...data].map((item) => [item.id, item])).values(),
  ];
  const addEvent = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    mutation.mutate({
      workflow: String(form.get("workflow")),
      label: String(form.get("label")),
      notes: String(form.get("notes")),
      occurred_at: new Date().toISOString(),
      comparison_window_days: 7,
    });
  };
  return (
    <div className="page-grid">
      <Card className="span-3 optimization-hero">
        <div>
          <span className="eyebrow">OPTIMIZATION EVIDENCE</span>
          <h2>把每次优化变成可复现的数字</h2>
          <p>
            以事件时间为界，自动比较同一 workflow 前后等长窗口的 ET 与 Token。
          </p>
        </div>
        <button className="primary-button" onClick={() => setOpen(true)}>
          <Sparkles size={16} />
          标记优化事件
        </button>
      </Card>
      {all.map((item) => (
        <Card key={item.id} className="optimization-card">
          <div className="optimization-title">
            <span>
              <CheckCircle2 size={18} />
            </span>
            <div>
              <h3>{item.label}</h3>
              <p>
                {item.workflow} · {item.comparison.window_days} 天窗口
              </p>
            </div>
          </div>
          <div className="reduction">
            <strong>{formatPercent(item.comparison.et_change_percent)}</strong>
            <span>ET 变化</span>
          </div>
          <div className="before-after">
            <div>
              <span>优化前</span>
              <b>{formatNumber(item.comparison.before.et)} ET</b>
              <i>
                <em style={{ width: "100%" }} />
              </i>
            </div>
            <ArrowDownRight size={18} />
            <div>
              <span>优化后</span>
              <b>{formatNumber(item.comparison.after.et)} ET</b>
              <i>
                <em
                  style={{
                    width: `${Math.max(12, 100 + (item.comparison.et_change_percent ?? 0))}%`,
                  }}
                />
              </i>
            </div>
          </div>
          <p className="optimization-note">{item.notes}</p>
        </Card>
      ))}
      {open && (
        <div className="modal-backdrop" onMouseDown={() => setOpen(false)}>
          <form
            className="modal"
            onSubmit={addEvent}
            onMouseDown={(event) => event.stopPropagation()}
          >
            <div className="modal-head">
              <div>
                <h2>标记优化事件</h2>
                <p>系统将按事件时间计算前后窗口。</p>
              </div>
              <button
                type="button"
                className="icon-button"
                onClick={() => setOpen(false)}
                aria-label="关闭"
              >
                <X size={18} />
              </button>
            </div>
            <label>
              Workflow
              <input
                name="workflow"
                required
                defaultValue="release-regression-check"
              />
            </label>
            <label>
              事件名称
              <input name="label" required placeholder="例如：缩减工具上下文" />
            </label>
            <label>
              备注
              <textarea name="notes" rows={3} placeholder="记录具体改动" />
            </label>
            <div className="modal-actions">
              <button
                type="button"
                className="ghost-button"
                onClick={() => setOpen(false)}
              >
                取消
              </button>
              <button className="primary-button">保存并计算</button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}

function Loading() {
  return (
    <div className="loading">
      <Activity className="spin" />
      加载观测数据
    </div>
  );
}

export function App() {
  const queryClient = useQueryClient();
  const { user, photo, signOut, refreshProfile } = useAuth();
  const [selectedDataSource, setSelectedDataSource] = useState<DataSource>(dataSourceFromStorage);
  const directoryCapabilities = useQuery({
    queryKey: ["directory", "capabilities", user?.id, user?.directory_scope_key],
    queryFn: directoryApi.capabilities,
    enabled: selectedDataSource === "apim" && canAccessMenu(user, "organization-management"),
    refetchInterval: 30_000,
  });
  const acceptedUrl = useRef(window.location.href);
  useEffect(() => {
    if (
      directoryCapabilities.data &&
      directoryCapabilities.data.permission_revision > (user?.directory_permission_revision ?? 0)
    ) void refreshProfile();
  }, [directoryCapabilities.data?.permission_revision, user?.directory_permission_revision, refreshProfile]);
  const [requestedPage, setPage] = useState<Page>(() =>
    normalizePageForSource(selectedDataSource, pageFromUrl()));
  const page = normalizePageForAccess(selectedDataSource, requestedPage, user);
  const routedPage = page;

  useEffect(() => {
    const syncPageFromUrl = (event: Event) => {
      const nextUrl = window.location.href;
      const sync = () => {
        if (window.location.href !== nextUrl) window.history.replaceState(null, "", nextUrl);
        const nextSource = dataSourceFromStorage();
        const requestedPage = pageFromUrl();
        const nextPage = normalizePageForAccess(nextSource, requestedPage, user);
        setSelectedDataSource(nextSource);
        setPage(nextPage);
        if (nextPage !== requestedPage) {
          const url = new URL(window.location.href);
          url.searchParams.set("page", nextPage);
          window.history.replaceState(null, "", url);
        }
        acceptedUrl.current = window.location.href;
      };
      if (event.type !== "popstate") sync();
      else if (!confirmDirectoryLeave(sync)) window.history.pushState(null, "", acceptedUrl.current);
    };
    window.addEventListener("popstate", syncPageFromUrl);
    window.addEventListener(FINOPS_NAVIGATE_EVENT, syncPageFromUrl);
    return () => {
      window.removeEventListener("popstate", syncPageFromUrl);
      window.removeEventListener(FINOPS_NAVIGATE_EVENT, syncPageFromUrl);
    };
  }, [user]);

  useEffect(() => {
    const url = new URL(window.location.href);
    localStorage.setItem(DATA_SOURCE_STORAGE_KEY, selectedDataSource);
    if (routedPage !== requestedPage) setPage(routedPage);
    if (
      url.searchParams.get("source") === selectedDataSource
      && url.searchParams.get("page") === routedPage
    ) return;
    url.searchParams.set("source", selectedDataSource);
    url.searchParams.set("page", routedPage);
    window.history.replaceState(null, "", url);
  }, [requestedPage, routedPage, selectedDataSource]);

  const [searchOpen, setSearchOpen] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(sidebarOpenFromCookie);
  const [sidebarOpenMobile, setSidebarOpenMobile] = useState(false);
  const [collapsedNavGroups, setCollapsedNavGroups] = useState<Record<string, boolean>>({});
  const toggleNavGroup = (label: string) => setCollapsedNavGroups(current => ({ ...current, [label]: !current[label] }));
  const [nativeRouteDrawerOpen, setNativeRouteDrawerOpen] = useState(false);
  const [modelRouterDrawerOpen, setModelRouterDrawerOpen] = useState(false);
  const [gatewayReleaseDrawerOpen, setGatewayReleaseDrawerOpen] = useState(false);
  const [nativeRouteAddOpen, setNativeRouteAddOpen] = useState(false);
  const [sidebarWidth, setSidebarWidth] = useState(sidebarWidthFromStorage);
  const [finopsDays, setFinopsDays] = useState<UsageWindowRange>("month");
  const [finopsScope, setFinopsScope] = useState<FinOpsScope>({});
  const isMobile = useIsMobile();
  const currentFinopsFilters = useMemo<UsageFilters>(
    () => defaultApimFilters(finopsDays, finopsScope),
    [finopsDays, finopsScope],
  );
  const anomalyQuery = useQuery({
    ...finopsQueries.anomalies(currentFinopsFilters),
    enabled: selectedDataSource === "apim" && canAccessMenu(user, "finops-governance") && page !== "user-settings" && page !== "my-usage",
    refetchInterval: 5 * 60_000,
  });
  const anomalyCount = anomalyQuery.data?.length ?? 0;
  const menuQueryOptions = {
    enabled: selectedDataSource === "apim",
    staleTime: Infinity,
    refetchOnMount: false as const,
    refetchOnWindowFocus: false as const,
    refetchInterval: false as const,
    retry: false as const,
  };
  const menuRegistry = useQuery({ ...finopsQueries.registry(), ...menuQueryOptions });
  const menuPersonalModels = useQuery({
    queryKey: ["user-settings", user?.id, "models"], queryFn: userSettingsApi.models,
    enabled: menuQueryOptions.enabled && !hasMenuPermission(user, "models"),
  });
  const menuPools = useQuery({ ...finopsQueries.modelBackendPools(), ...menuQueryOptions });
  const menuRouters = useQuery({
    ...menuQueryOptions,
    queryKey: hasMenuPermission(user, "model-router") ? finopsKeys.modelRouters : finopsKeys.assignedModelRouters(user?.id ?? ""),
    queryFn: async () => hasMenuPermission(user, "model-router") ? await dataSource.modelRouters() : await dataSource.assignedModelRouters(),
  });
  const menuReleases = useQuery({
    ...finopsQueries.gatewayReleases(), ...menuQueryOptions,
    enabled: menuQueryOptions.enabled && page === "gateway-releases",
  });
  const menuApplications = useQuery({
    ...finopsQueries.gatewayApplications(), ...menuQueryOptions,
    enabled: menuQueryOptions.enabled && canAccessMenu(user, "applications"),
  });
  const menuCounts: Partial<Record<Page, { count: number | undefined; failed: boolean }>> = {
    models: hasMenuPermission(user, "models")
      ? { count: menuRegistry.data?.models.length, failed: menuRegistry.isError }
      : { count: menuPersonalModels.data?.items.length, failed: menuPersonalModels.isError },
    "apim-native-routes": {
      count: menuRegistry.data && menuPools.data
        ? nativeRouteManagedModels(menuRegistry.data).filter(model =>
          menuPools.data!.some(pool => pool.model_id === model.id)).length : undefined,
      failed: menuRegistry.isError || menuPools.isError,
    },
    "model-router": { count: menuRouters.data?.items.length, failed: menuRouters.isError },
    "gateway-releases": { count: menuReleases.data?.items.length, failed: menuReleases.isError },
    applications: { count: menuApplications.data?.total, failed: menuApplications.isError },
  };
  const [assistantConversationId, setAssistantConversationId] = useState(
    () => new URLSearchParams(window.location.search).get("conversation"),
  );
  useEffect(() => {
    if (page === "apim-native-routes") return;
    setNativeRouteDrawerOpen(false);
    setNativeRouteAddOpen(false);
  }, [page]);
  useEffect(() => {
    if (page === "gateway-releases") return;
    setGatewayReleaseDrawerOpen(false);
  }, [page]);
  useEffect(() => {
    if (page === "model-router") return;
    setModelRouterDrawerOpen(false);
  }, [page]);
  const prefetchNavigation = (nextPage: Page) => {
    if (!canAccessMenu(user, nextPage)) return;
    if ((nextPage === "models" || nextPage === "model-router") && !hasMenuPermission(user, nextPage)) return;
    if (nextPage === "user-settings" || nextPage === "my-usage") return;
    if (nextPage === "client-downloads") return;
    if (selectedDataSource === "github-copilot") {
      prefetchGithubCopilotPage(queryClient, nextPage);
      return;
    }
    prefetchApimPage(queryClient, nextPage, currentFinopsFilters);
  };
  const sidebarResize = useRef<{
    startX: number;
    startWidth: number;
    currentWidth: number;
    cleanup: () => void;
  } | null>(null);
  const sidebarRailDragged = useRef(false);
  const sidebarDrag = useRef<{
    pointerId: number;
    startY: number;
    startScrollTop: number;
    moved: boolean;
  } | null>(null);
  const suppressSidebarClick = useRef(false);

  const persistSidebarWidth = (width: number) => {
    localStorage.setItem(SIDEBAR_WIDTH_STORAGE_KEY, String(Math.round(width)));
  };

  const selectDataSource = (next: DataSource) => {
    const select = () => {
      setSelectedDataSource(next);
      setAssistantConversationId(null);
      localStorage.setItem(DATA_SOURCE_STORAGE_KEY, next);
      setFinopsScope({});
      const nextPage = normalizePageForAccess(next, page, user);
      if (nextPage !== page) setPage(nextPage);
      const url = new URL(window.location.href);
      url.searchParams.set("source", next);
      url.searchParams.set("page", nextPage);
      url.searchParams.delete("runtime");
      url.searchParams.delete("request");
      url.searchParams.delete("chart");
      url.searchParams.delete("conversation");
      url.searchParams.delete("application");
      window.history.replaceState(null, "", url);
      window.dispatchEvent(new Event(FINOPS_NAVIGATE_EVENT));
    };
    if (next !== selectedDataSource) confirmDirectoryLeave(select);
    else select();
  };

  const toggleSidebar = () => {
    if (isMobile) {
      setSidebarOpenMobile((open) => !open);
      return;
    }
    setSidebarOpen((open) => {
      const next = !open;
      document.cookie = `${SIDEBAR_COOKIE_NAME}=${next}; Path=/; Max-Age=${SIDEBAR_COOKIE_MAX_AGE}; SameSite=Lax`;
      return next;
    });
  };

  const startSidebarResize = (event: React.MouseEvent<HTMLButtonElement>) => {
    if (event.button !== 0) return;
    event.preventDefault();
    event.stopPropagation();
    sidebarRailDragged.current = false;
    sidebarResize.current?.cleanup();
    const resize = {
      startX: event.clientX,
      startWidth: sidebarWidth,
      currentWidth: sidebarWidth,
      cleanup: () => {},
    };
    const move = (moveEvent: MouseEvent) => {
      if (moveEvent.clientX === resize.startX) return;
      sidebarRailDragged.current = true;
      const next = clampSidebarWidth(
        resize.startWidth + moveEvent.clientX - resize.startX,
      );
      resize.currentWidth = next;
      setSidebarWidth(next);
      moveEvent.preventDefault();
    };
    const finish = () => {
      persistSidebarWidth(resize.currentWidth);
      resize.cleanup();
      sidebarResize.current = null;
      document.body.classList.remove("is-resizing-sidebar");
    };
    resize.cleanup = () => {
      document.removeEventListener("mousemove", move);
      document.removeEventListener("mouseup", finish);
    };
    sidebarResize.current = resize;
    document.addEventListener("mousemove", move, { passive: false });
    document.addEventListener("mouseup", finish);
    document.body.classList.add("is-resizing-sidebar");
  };

  const handleSidebarRailClick = () => {
    if (!sidebarRailDragged.current) toggleSidebar();
  };

  const startSidebarDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.pointerType !== "mouse" || event.button !== 0) return;
    sidebarDrag.current = {
      pointerId: event.pointerId,
      startY: event.clientY,
      startScrollTop: event.currentTarget.scrollTop,
      moved: false,
    };
  };

  const moveSidebarDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    const drag = sidebarDrag.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const delta = event.clientY - drag.startY;
    if (!drag.moved && Math.abs(delta) < 4) return;
    if (!drag.moved) {
      event.currentTarget.setPointerCapture(event.pointerId);
    }
    drag.moved = true;
    event.currentTarget.classList.add("is-dragging");
    event.currentTarget.scrollTop = drag.startScrollTop - delta;
    event.preventDefault();
  };

  const finishSidebarDrag = (event: React.PointerEvent<HTMLDivElement>) => {
    const drag = sidebarDrag.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    event.currentTarget.classList.remove("is-dragging");
    suppressSidebarClick.current = drag.moved;
    sidebarDrag.current = null;
  };
  const navigatePage = (next: Page, requestId?: string) => {
    next = normalizePageForAccess(selectedDataSource, next, user);
    const navigate = () => {
      setPage(next);
      const url = new URL(window.location.href);
      url.searchParams.set("page", next);
      url.searchParams.delete("runtime");
      url.searchParams.delete("tab");
      if (next !== "model-router") url.searchParams.delete("router");
      url.searchParams.delete("application");
      if (next !== "pinned-report") url.searchParams.delete("chart");
      // The open thread belongs to the assistant page alone. Leaving it in the URL would
      // put a stale conversation back on screen the next time that page is opened from
      // the nav, which reads as the nav entry having its own memory.
      if (next !== "assistant") url.searchParams.delete("conversation");
      if (requestId) url.searchParams.set("request", requestId);
      else url.searchParams.delete("request");
      window.history.replaceState(null, "", url);
      window.dispatchEvent(new Event(FINOPS_NAVIGATE_EVENT));
    };
    if (next !== page) confirmDirectoryLeave(navigate);
    else navigate();
  };
  /** Keeps `?conversation=` in step with the thread the assistant page has open, so a
   *  thread survives a refresh and can be linked to. */
  const setAssistantConversation = (id: string | undefined) => {
    setAssistantConversationId(id ?? null);
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("conversation", id);
    else url.searchParams.delete("conversation");
    window.history.replaceState(null, "", url);
  };
  /** The floating panel's handover: it closes itself and this opens the same thread on
   *  the full page, which is why the two surfaces need no shared live state. */
  const openAssistantPage = (conversationId?: string) => {
    if (!canAccessMenu(user, "assistant")) return;
    setAssistantConversationId(conversationId ?? null);
    setPage("assistant");
    const url = new URL(window.location.href);
    url.searchParams.set("page", "assistant");
    if (conversationId) url.searchParams.set("conversation", conversationId);
    else url.searchParams.delete("conversation");
    window.history.replaceState(null, "", url);
  };
  useEffect(() => {
    const handleCreateInvocationShortcut = (event: KeyboardEvent) => {
      if (selectedDataSource !== "apim" || !canAccessMenu(user, "finops-invoke")) return;
      if (event.key.toLowerCase() !== "c" || event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.target instanceof HTMLElement && event.target.closest("input, textarea, select, [contenteditable='true']")) return;
      event.preventDefault();
      navigatePage("finops-invoke");
    };
    document.addEventListener("keydown", handleCreateInvocationShortcut);
    return () => document.removeEventListener("keydown", handleCreateInvocationShortcut);
  }, [selectedDataSource, user]);
  const sourcePages = selectedDataSource === "apim" ? apimPages : githubCopilotPages;
  const pageInfo = sourcePages.find((item) => item.id === page) ?? {
    id: page,
    label:
      page === "model-router"
        ? "模型智能路由"
        : page === "apim-native-routes"
        ? "模型负载均衡"
        : page === "gateway-releases"
          ? "发布历史"
        : page === "applications"
          ? "订阅管理"
        : page === "settings"
          ? "系统配置"
          : "模型管理",
    icon:
      page === "model-router"
        ? Workflow
        : page === "apim-native-routes"
        ? Network
        : page === "gateway-releases"
          ? History
        : page === "applications"
          ? KeyRound
        : page === "settings"
          ? Settings
          : Cpu,
  };
  const finopsPage = page.startsWith("finops-");
  // Full-bleed pages: they draw their own header and own their scrolling, so the host
  // must not add the 24px page padding the card-based routes need. Leaving the assistant
  // out of this put a 24px inset around its whole two-pane surface, which pushed the
  // thread rail's border away from the card wall it is supposed to sit against.
  const workspacePage = page === "client-downloads" || finopsPage || page === "models" || page === "budgets" || page.startsWith("copilot-") || page === "pinned-report" || page === "assistant" || page === "user-settings" || page === "my-usage" || page === "organization-management" || page === "permission-management";  type NavGroup = {
    label: string;
    items: Array<{
      label: string;
      icon: typeof Activity;
      page: Page;
    }>;
  };
  const navGroups: NavGroup[] = [
    {
      label: "AI FinOps",
      items: [
        { label: "FinOps助手", icon: Sparkles, page: "assistant" },
        ...(selectedDataSource === "apim"
          ? [{ label: "报表中心", icon: FileSpreadsheet, page: "pinned-report" as Page }]
          : []),
      ],
    },
    {
      label: "AI 用量治理",
      items: sourcePages.filter((item) => item.id !== "budgets")
        .map((item) => ({ label: item.label, icon: item.icon, page: item.id })),
    },
  ];
  if (selectedDataSource === "apim") {
    navGroups.push({
      label: "模型平台",
      items: [
        { label: "模型管理", icon: Cpu, page: "models" },
        { label: "负载均衡", icon: Network, page: "apim-native-routes" },
        { label: "模型路由", icon: Workflow, page: "model-router" },
        { label: "发布历史", icon: History, page: "gateway-releases" },
        { label: "订阅管理", icon: KeyRound, page: "applications" },
      ],
    });
  }
  navGroups.push({
    label: "组织治理",
    items: [
      ...(selectedDataSource === "apim"
        ? [
            { label: "组织管理", icon: FolderTree, page: "organization-management" as Page },
            ...sourcePages.filter((item) => item.id === "budgets")
              .map((item) => ({ label: item.label, icon: item.icon, page: item.id })),
          ]
        : []),
      { label: "权限管理", icon: ShieldCheck, page: "permission-management" },
    ],
  });
  navGroups.push({
    label: "平台设置",
    items: [
      { label: "系统设置", icon: Settings, page: "settings" },
    ],
  });
  const visibleNavGroups = navGroups
    .map((group) => ({ ...group, items: group.items.filter((item) => canAccessMenu(user, item.page)) }))
    .filter((group) => group.items.length > 0);
  // The invocation console is deliberately absent from the sidebar: the header already
  // has 新建调用 with a keyboard shortcut, and two rows pointing at one page is clutter.
  // It stays in the palette because dropping the nav entry would otherwise make a page
  // that still exists unsearchable -- a silent loss the de-duplication never asked for.
  const searchablePages = [
    { id: "user-settings" as Page, label: "用户设置", icon: Settings },
    { id: "my-usage" as Page, label: "我的用量", icon: ChartColumnIncreasing },
    { id: "client-downloads" as Page, label: "下载客户端", icon: Download },
    ...visibleNavGroups.flatMap((group) => group.items.map((item) => ({ id: item.page, label: item.label, icon: item.icon }))),
    ...(selectedDataSource === "apim"
      ? [{ id: "finops-invoke" as Page, label: "调用测试", icon: Zap }]
      : []),
  ].filter((item) => canAccessMenu(user, item.id));
  return (
    <div
      className="app-shell"
      data-sidebar-state={sidebarOpen ? "expanded" : "collapsed"}
      style={{
        "--sidebar-width": `${sidebarWidth}px`,
        "--sidebar-collapsed-width": `${SIDEBAR_COLLAPSED_WIDTH}px`,
        "--sidebar-layout-width": `${sidebarOpen ? sidebarWidth : SIDEBAR_COLLAPSED_WIDTH}px`,
      } as CSSProperties}
    >
      {sidebarOpenMobile && (
        <button
          type="button"
          className="sidebar-mobile-overlay"
          aria-label="关闭导航栏"
          onClick={() => setSidebarOpenMobile(false)}
        />
      )}
      <div
        className="sidebar-peer"
        data-state={sidebarOpen ? "expanded" : "collapsed"}
        data-collapsible={sidebarOpen ? "" : "icon"}
      >
        <div className="sidebar-gap" data-slot="sidebar-gap" />
        <aside
          className={sidebarOpenMobile ? "open" : ""}
          data-state={sidebarOpen ? "expanded" : "collapsed"}
          data-collapsible={sidebarOpen ? "" : "icon"}
          data-slot="sidebar-container"
        >
        <NavTooltip.Provider delay={0} closeDelay={0}>
        <div className="sidebar-inner" data-sidebar="sidebar">
          <div className="sidebar-header" data-sidebar="header">
          <ul className="sidebar-menu">
            <li className="sidebar-menu-item workspace-menu-item">
              <div className="workspace-switcher">
                <span className="workspace-icon-slot" aria-hidden="true"><span><TurnstileMark size={16} /></span></span>
                <b data-no-localize>Turnstile</b>
              </div>
              <DropdownMenu>
                <SidebarHint label="切换数据源" enabled={!sidebarOpen && !isMobile}>
                <DropdownMenuTrigger className="workspace-source-switcher" aria-label="切换数据源">
                  <span className="workspace-source-logo" aria-hidden="true">
                    {selectedDataSource === "apim" ? <ApimLogo size={17} /> : <CopilotLogo size={17} />}
                  </span>
                  <ChevronDown className="workspace-switcher-chevron" size={14} />
                </DropdownMenuTrigger>
                </SidebarHint>
                <DropdownMenuContent align="end" sideOffset={6} className="workspace-source-menu">
                  <DropdownMenuItem onClick={() => selectDataSource("apim")}>
                    <ApimLogo size={17} />
                    <span>APIM</span>
                  </DropdownMenuItem>
                  <DropdownMenuItem onClick={() => selectDataSource("github-copilot")}>
                    <CopilotLogo size={17} />
                    <span>GitHub Copilot</span>
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
              {!isMobile && <SidebarHint label="展开导航栏" enabled={!sidebarOpen}>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                className="sidebar-header-toggle"
                aria-label="切换导航栏"
                aria-expanded={sidebarOpen}
                onClick={toggleSidebar}
              >
                <PanelLeft size={16} />
              </Button>
              </SidebarHint>}
              <button
                className="icon-button sidebar-close"
                aria-label="关闭导航栏"
                onClick={() => setSidebarOpenMobile(false)}
              >
                <PanelLeftClose size={16} />
              </button>
            </li>
          </ul>
          <ul className="sidebar-menu sidebar-search-menu">
            <li className="sidebar-menu-item">
              <SidebarHint label="搜索..." enabled={!sidebarOpen && !isMobile}>
              <button className="sidebar-menu-button sidebar-search-trigger" type="button" aria-label="搜索..." onClick={() => { setSearchOpen(true); setSidebarOpenMobile(false); }}>
                <Search size={16} />
                <span>搜索...</span>
                <kbd><span>⌘</span>K</kbd>
              </button>
              </SidebarHint>
            </li>
            {selectedDataSource === "apim" && canAccessMenu(user, "finops-invoke") && <li className="sidebar-menu-item">
              <SidebarHint label="新建调用" enabled={!sidebarOpen && !isMobile}>
              <button
                className={`sidebar-menu-button sidebar-quick-action ${page === "finops-invoke" ? "active" : ""}`}
                aria-current={page === "finops-invoke" ? "page" : undefined}
                aria-label="新建调用"
                type="button"
                onClick={() => {
                  navigatePage("finops-invoke");
                  setSidebarOpenMobile(false);
                }}
              >
                <SquarePen size={16} />
                <span>新建调用</span>
                <kbd>C</kbd>
              </button>
              </SidebarHint>
            </li>}
            {canAccessMenu(user, "my-usage") && <li className="sidebar-menu-item">
              <SidebarHint label="我的用量" enabled={!sidebarOpen && !isMobile}>
              <button
                className={`sidebar-menu-button sidebar-quick-action ${page === "my-usage" ? "active" : ""}`}
                aria-current={page === "my-usage" ? "page" : undefined}
                aria-label="我的用量"
                type="button"
                onClick={() => {
                  navigatePage("my-usage");
                  setSidebarOpenMobile(false);
                }}
              >
                <ChartColumnIncreasing size={16} />
                <span>我的用量</span>
              </button>
              </SidebarHint>
            </li>}
            {canAccessMenu(user, "client-downloads") && <li className="sidebar-menu-item">
              <SidebarHint label="下载客户端" enabled={!sidebarOpen && !isMobile}>
              <button
                className={`sidebar-menu-button sidebar-quick-action ${page === "client-downloads" ? "active" : ""}`}
                aria-current={page === "client-downloads" ? "page" : undefined}
                aria-label="下载客户端"
                data-page="client-downloads"
                type="button"
                onClick={() => {
                  navigatePage("client-downloads");
                  setSidebarOpenMobile(false);
                }}
              >
                <Download size={16} />
                <span>下载客户端</span>
              </button>
              </SidebarHint>
            </li>}
          </ul>
          </div>
          <div
            className="sidebar-scroll sidebar-content"
            aria-label="主导航"
            onPointerDown={startSidebarDrag}
            onPointerMove={moveSidebarDrag}
            onPointerUp={finishSidebarDrag}
            onPointerCancel={finishSidebarDrag}
            onClickCapture={(event) => {
              if (!suppressSidebarClick.current) return;
              event.preventDefault();
              event.stopPropagation();
              suppressSidebarClick.current = false;
            }}
          >
            <nav>
              {visibleNavGroups.map((group, index) => (
                <div className="nav-group sidebar-group" key={group.label}>
                  <button
                    type="button"
                    className="nav-label nav-group-trigger"
                    aria-expanded={!collapsedNavGroups[group.label]}
                    aria-controls={`nav-group-${index}`}
                    onClick={() => toggleNavGroup(group.label)}
                  >
                    <span>{group.label}</span>
                    <ChevronRight size={14} className="pinned-group-caret" aria-hidden="true" />
                  </button>
                  <div id={`nav-group-${index}`} className="sidebar-group-content" hidden={(sidebarOpen || isMobile) && Boolean(collapsedNavGroups[group.label])}>
                    <ul className="sidebar-menu sidebar-nav-menu">
                      {group.items.map((item) => (
                        <li className="sidebar-menu-item" key={item.label}>
                          <SidebarHint label={item.label} enabled={!sidebarOpen && !isMobile}>
                          <button
                            className={`sidebar-menu-button ${item.page === page ? "active" : ""}`}
                            aria-current={item.page === page ? "page" : undefined}
                            aria-label={item.label}
                            onMouseEnter={() => prefetchNavigation(item.page)}
                            onFocus={() => prefetchNavigation(item.page)}
                            data-page={item.page}
                            onClick={() => {
                              navigatePage(item.page);
                              setSidebarOpenMobile(false);
                            }}
                          >
                            <item.icon size={16} />
                            <span>{item.label}</span>
                            {menuCounts[item.page] && <em data-no-localize>
                              {menuCounts[item.page]!.count ?? (menuCounts[item.page]!.failed
                                ? "—" : <span className="sidebar-count-skeleton" aria-hidden="true" />)}
                            </em>}
                            {item.page === "finops-governance" && anomalyCount > 0 && <em>{anomalyCount}</em>}
                          </button>
                          </SidebarHint>
                        </li>
                      ))}
                    </ul>
                  </div>
                </div>
              ))}
            </nav>
          </div>
          <div className="sidebar-footer" data-sidebar="footer">
            <div className="sidebar-footer-actions">
              {/* Who is signed in, and the only way out. The sign-in method is shown as a
                  small mark on the avatar rather than as text: on a shared screen the
                  difference between a real Microsoft identity and a temporary demo account
                  is worth seeing at a glance, and it costs no room. */}
              {user && (
                <DropdownMenu>
                  <DropdownMenuTrigger className="sidebar-account" title={user.email}>
                    {photo ? (
                      <img className="sidebar-avatar" src={photo} alt="" />
                    ) : (
                      <span className="sidebar-avatar" aria-hidden="true">
                        {(user.name ?? user.email).trim().charAt(0).toUpperCase() || "?"}
                      </span>
                    )}
                    <span className="sidebar-account-text">
                      {/* A password account has no name to show, so the email is the
                          identity rather than a subtitle under an invented one. */}
                      <b data-no-localize>{user.name ?? user.email}</b>
                      {user.name && <small data-no-localize>{user.email}</small>}
                    </span>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="start" side="top" sideOffset={8} className="sidebar-help-menu">
                    <DropdownMenuItem onClick={() => { navigatePage("user-settings"); setSidebarOpenMobile(false); }}>
                      <Settings size={16} />
                      <span>用户设置</span>
                    </DropdownMenuItem>
                    {canAccessMenu(user, "client-downloads") && <DropdownMenuItem onClick={() => { navigatePage("client-downloads"); setSidebarOpenMobile(false); }}>
                      <Download size={16} />
                      <span>下载客户端</span>
                    </DropdownMenuItem>}
                    <DropdownMenuItem onClick={() => void signOut()}>
                      <LogOut size={16} />
                      <span>退出登录</span>
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              )}
            </div>
          </div>
        </div>
        <button
          type="button"
          className="sidebar-resize-rail"
          data-sidebar="rail"
          data-slot="sidebar-rail"
          aria-label="切换导航栏"
          title="切换导航栏"
          tabIndex={-1}
          onClick={handleSidebarRailClick}
          onMouseDown={startSidebarResize}
        />
        </NavTooltip.Provider>
        </aside>
      </div>
      <SearchCommand
        open={searchOpen}
        onOpenChange={setSearchOpen}
        items={searchablePages}
        onSelect={(id) => navigatePage(id as Page)}
      />
      <main>
        {!workspacePage && page !== "settings" && (
          <header className="topbar settings-mobile-topbar">
            <div className="settings-mobile-topbar-actions">
              <Button
                variant="ghost"
                size="icon-sm"
                className="menu-button"
                aria-label="切换导航栏"
                title="切换导航栏"
                onClick={toggleSidebar}
              >
                <PanelLeft size={16} />
              </Button>
              {selectedDataSource === "apim" && page === "apim-native-routes" && <Button type="button" variant="ghost" size="icon-sm" aria-label="打开模型负载均衡列表" title="打开模型负载均衡列表" onClick={() => setNativeRouteDrawerOpen(true)}><List size={16} /></Button>}
              {selectedDataSource === "apim" && page === "model-router" && <Button type="button" variant="ghost" size="icon-sm" aria-label="模型路由器" title="模型路由器" onClick={() => setModelRouterDrawerOpen(true)}><List size={16} /></Button>}
              {selectedDataSource === "apim" && page === "gateway-releases" && <Button type="button" variant="ghost" size="icon-sm" aria-label="打开发布列表" title="打开发布列表" onClick={() => setGatewayReleaseDrawerOpen(true)}><List size={16} /></Button>}
            </div>
            <strong>{pageInfo.label}</strong>
            <div id="mobile-topbar-end-actions" className="settings-mobile-topbar-end-actions">
              {selectedDataSource === "apim" && page === "apim-native-routes" && user?.role === "owner" && <Button type="button" variant="ghost" size="icon-sm" className="settings-mobile-topbar-end-action" aria-label="添加后端池" title="添加后端池" onClick={() => setNativeRouteAddOpen(true)}><Plus size={16} /></Button>}
            </div>
          </header>
        )}
        <div
          className={`page ${page === "settings" ? "settings-host" : ""} ${page === "models" || page === "apim-native-routes" || page === "gateway-releases" || page === "applications" || page === "model-router" ? "registry-workspace-host" : ""} ${workspacePage ? "finops-workspace-host" : ""}`}
        >
          {page === "settings" && <SettingsPage key={selectedDataSource} dataSource={selectedDataSource} onToggleSidebar={toggleSidebar} />}
          {page === "user-settings" && <UserSettingsPage onToggleSidebar={toggleSidebar} />}
          {page === "my-usage" && <MyUsagePage onToggleSidebar={toggleSidebar} />}
          {page === "client-downloads" && <ClientDownloadsPage key={user?.id} onToggleSidebar={toggleSidebar} />}
          {page === "permission-management" && <PermissionManagementPage onToggleSidebar={toggleSidebar} />}
          {selectedDataSource === "apim" && page === "organization-management" && <OrganizationManagementPage
            onToggleSidebar={toggleSidebar} capabilities={directoryCapabilities.data}
            capabilitiesError={directoryCapabilities.error} />}
          {selectedDataSource === "apim" && page === "models" && <ModelManagementPage onToggleSidebar={toggleSidebar} />}
          {selectedDataSource === "apim" && page === "apim-native-routes" && <ApimNativeRoutesPage routeDrawerOpen={nativeRouteDrawerOpen} onRouteDrawerOpenChange={setNativeRouteDrawerOpen} addOpen={nativeRouteAddOpen} onAddOpenChange={setNativeRouteAddOpen} />}
          {selectedDataSource === "apim" && page === "gateway-releases" && <GatewayReleasesPage releaseDrawerOpen={gatewayReleaseDrawerOpen} onReleaseDrawerOpenChange={setGatewayReleaseDrawerOpen} />}
          {selectedDataSource === "apim" && page === "applications" && <ApplicationsPage />}
          {selectedDataSource === "apim" && page === "model-router" && <ModelRouterPage routerDrawerOpen={modelRouterDrawerOpen} onRouterDrawerOpenChange={setModelRouterDrawerOpen} />}
          {page === "assistant" && (
            <AssistantPage
              key={selectedDataSource}
              source={selectedDataSource}
              conversationId={assistantConversationId}
              onConversationChange={setAssistantConversation}
              onToggleSidebar={toggleSidebar}
            />
          )}
          {selectedDataSource === "apim" && page === "pinned-report" && (
            <ReportCenterPage onToggleSidebar={toggleSidebar} />
          )}
          {selectedDataSource === "apim" && renderApimPage({ page, onToggleSidebar: toggleSidebar, days: finopsDays, scope: finopsScope, onDaysChange: setFinopsDays, onScopeChange: setFinopsScope, onOpenRequest: (requestId) => navigatePage("finops-requests", requestId) })}
          {selectedDataSource === "github-copilot" && githubCopilotOwnsPage(page) && renderGithubCopilotPage(page, toggleSidebar)}
        </div>
      </main>
      {/* SmartHive's `isFloatingChatRouteSuppressed`, and for its reason: the full page
          already owns this conversation, so a floating copy of it would be duplication
          the reader has to reconcile. */}
      {canAccessMenu(user, "assistant") && page !== "assistant" && (
        <AssistantPanel
          key={selectedDataSource}
          source={selectedDataSource}
          onOpenFullPage={openAssistantPage}
        />
      )}
    </div>
  );
}
