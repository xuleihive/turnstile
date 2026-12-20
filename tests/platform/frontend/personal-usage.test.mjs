import assert from "node:assert/strict"
import { createRequire } from "node:module"
import test from "node:test"
import { fileURLToPath } from "node:url"
import { runInNewContext } from "node:vm"

const frontendRequire = createRequire(new URL("../../../frontend/package.json", import.meta.url))
const { rolldown } = await import(frontendRequire.resolve("rolldown"))
const compiled = {}
for (const [name, path] of Object.entries({
  account: "pages/user-settings-page.tsx", usage: "pages/my-usage-page.tsx",
  models: "pages/model-management-page.tsx",
  detail: "components/model-management/model-usage-detail.tsx",
  access: "lib/menu-access.ts",
})) {
  const entry = fileURLToPath(new URL(`../../../frontend/src/${path}`, import.meta.url))
  const bundle = await rolldown({ input: entry, external: id => id !== entry,
    transform: { jsx: { runtime: "automatic" } }, treeshake: false,
    plugins: [{ name: "model-view-test", transform(source, id) {
      if (id !== entry) return null
      return name === "models" ? `${source}\nexport { ModelRow }`
        : name === "detail" ? `${source}\nexport { ModelUsageContent, PersonalModelUsageContent }` : null
    } }] })
  try { compiled[name] = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
}

function nodes(value) {
  if (Array.isArray(value)) return value.flatMap(nodes)
  return value && typeof value === "object" ? [value, ...nodes(value.props?.children)] : []
}

class ApiError extends Error {
  constructor(status) { super(`HTTP ${status}`); this.status = status }
}

function harness(user = { id: "me", role: "member" }) {
  const state = { user, queries: [], calls: [], invalidated: [], errors: {}, data: {}, now: Date.parse("2026-11-29T08:00:00Z") }
  const slots = []
  let cursor = 0
  const api = Object.fromEntries(["account", "models", "budget", "usage"].map(name => [
    name, (...args) => { state.calls.push({ name, args }); return {} },
  ]))
  const imports = {
    react: {
      useState(initial) {
        const index = cursor++
        if (!(index in slots)) slots[index] = typeof initial === "function" ? initial() : initial
        return [slots[index], next => { slots[index] = next }]
      },
      useMemo: compute => compute(),
      useEffect() {},
      useRef: current => ({ current }),
      useId: () => "test",
    },
    "react/jsx-runtime": frontendRequire("react/jsx-runtime"),
    "@tanstack/react-query": {
      useQueryClient: () => ({ invalidateQueries: options => state.invalidated.push(options) }),
      useMutation: () => ({ isPending: false, error: null }),
      useQueries: () => [],
      useQuery(options) {
        state.queries.push(options)
        if (options.enabled !== false) options.queryFn()
        return { isFetching: false, isLoading: false, error: state.errors[options.queryKey[2]] ?? null,
          data: state.data[options.queryKey[2]] }
      },
    },
    "../api/user-settings": { userSettingsApi: api },
    "../data-sources/apim/api": { ApiError, usageWindow: () => ({}), dataSource: { assignedModelRouters: () => {
      state.calls.push({ name: "routers", args: [] })
      return { items: [] }
    } } },
    "../data-sources/apim/queries": {
      finopsKeys: {},
      finopsQueries: new Proxy({}, { get: (_target, name) => (...args) => ({ queryKey: ["test", state.user.id, name, args[0]], queryFn: () => undefined }) }),
    },
    "../components/model-management/runtime-diagnostic-dialog": { useRuntimeDiagnostics: () => ({ attempts: [] }) },
    "../components/model-management/model-availability": { useModelAvailabilityCommand: () => ({}), ModelAvailabilityStatus: "ModelAvailabilityStatus", ModelAvailabilityDialog: "ModelAvailabilityDialog" },
    "../lib/model-inventory-filters": { modelInventoryFamily: () => "openai" },
    "../components/brand-logos": new Proxy({}, { get: (_target, name) => /From|Label$/.test(name) ? () => "openai" : name }),
    "../components/model-management/model-usage-detail": { modelDetailHref: id => `/?page=models&model=${id}`, openModelDetailLink() {} },
    "../providers/auth-provider": { useAuth: () => ({ user: state.user }) },
    "../providers/timezone-provider": { useTimezone: () => ({ timezone: "Asia/Shanghai" }) },
    "../locales/index": { getIntlLocale: () => "en-US" },
  }
  const load = (name, extra = {}) => {
    const exports = {}
    runInNewContext(compiled[name], { exports, URL, Error, Date: class extends Date { static now() { return state.now } },
      window: { location: { href: "http://localhost/?page=models" } }, require: id => extra[id] ?? imports[id] ?? new Proxy({}, { get: (_target, key) => key }) })
    return exports
  }
  const account = load("account")
  const usage = load("usage", { "./user-settings-page": account })
  const access = load("access", { "../api/auth": { canDownloadPlugin: () => false } })
  const models = load("models", { "../lib/menu-access": access })
  const detail = load("detail", {
    "../../api/user-settings": imports["../api/user-settings"],
    "../../data-sources/apim/api": imports["../data-sources/apim/api"],
    "../../data-sources/apim/queries": imports["../data-sources/apim/queries"],
    "../../providers/auth-provider": imports["../providers/auth-provider"],
    "../../providers/timezone-provider": imports["../providers/timezone-provider"],
    "../../locales/index": imports["../locales/index"],
    "../../lib/menu-access": access,
    "../../lib/pricing": { hasModelPrices: () => false },
    "./model-vendor-select": { modelVendorFromMetadata: () => "openai", ModelVendorLogo: "ModelVendorLogo" },
  })
  const render = page => {
    cursor = 0
    state.queries = []
    state.calls = []
    return page({ onToggleSidebar() {} })
  }
  return { state, account, access, models, detail, renderUsage: () => render(usage.MyUsagePage),
    renderModels: () => render(models.ModelManagementPage), renderAccount: () => render(account.UserSettingsPage),
    renderPersonalModel: model => render(() => detail.PersonalModelUsageContent({ model, registry: { runtimes: [] } })) }
}

test("personal usage uses only self-service budget and usage for every management role", () => {
  for (const group of ["user", "team_admin", "department_admin", "organization_admin", "owner"]) {
    const ui = harness({ id: "me", role: group === "owner" ? "owner" : "member",
      menu_permission_groups: [group], directory_scope_key: "entire-department" })
    ui.renderUsage()
    assert.deepEqual(ui.state.calls.map(call => call.name), ["budget", "usage"])
    assert.equal(ui.state.calls[1].args[1], "day")
    assert.equal(ui.state.calls[1].args[2], "Asia/Shanghai")
    for (const query of ui.state.queries) assert.deepEqual(Array.from(query.queryKey.slice(0, 2)), ["user-settings", "me"])
  }
})

test("existing model page filters the registry to self-authorized models", () => {
  const ui = harness({ id: "ordinary-user", role: "member", menu_permission_groups: ["user"] })
  ui.state.data.registry = { models: [{ id: "allowed" }, { id: "other" }], runtimes: [], providers: [], gateways: [] }
  ui.state.data.models = { items: [{ id: "allowed" }] }
  const tree = ui.renderModels()
  const workspace = nodes(tree).find(node => typeof node.type === "function" && node.type.name === "ModelWorkspace")
  assert.equal(workspace.props.readOnly, true)
  assert.deepEqual(Array.from(workspace.props.registry.models, model => model.id), ["allowed"])
  assert.equal(workspace.props.onAdd, undefined)
  assert.deepEqual(Array.from(ui.state.queries.find(query => query.queryKey[2] === "models").queryKey), ["user-settings", "ordinary-user", "models"])
  ui.state.user = { id: "another-user", role: "member" }
  ui.renderModels()
  assert.equal(ui.state.queries.find(query => query.queryKey[2] === "models").queryKey[1], "another-user")
})

test("ordinary users can open their model page without gaining management permissions", () => {
  const ui = harness()
  const ordinary = { role: "member", menu_permissions: ["user-settings", "finops-invoke"] }
  assert.equal(ui.access.canAccessMenu(ordinary, "models"), true)
  assert.equal(ui.access.canAccessMenu(ordinary, "model-router"), true)
  assert.equal(ui.access.hasMenuPermission(ordinary, "models"), false)
  assert.equal(ui.access.hasMenuPermission(ordinary, "model-router"), false)
  assert.equal(ui.access.canAccessMenu(null, "models"), false)
  assert.equal(ui.access.canAccessMenu({ role: "owner" }, "models"), true)
})

test("only a non-Owner global availability denial is an explicit unverified permission state", () => {
  for (const [role, menus, status, forbidden] of [
    ["member", ["models"], 403, true],
    ["owner", ["models"], 403, false],
    ["member", ["models"], 503, false],
    ["member", [], 403, false],
  ]) {
    const ui = harness({ id: "reader", role, menu_permissions: menus })
    ui.state.data.registry = { models: [{ id: "allowed" }], runtimes: [], providers: [], gateways: [] }
    ui.state.data.models = { items: [{ id: "allowed" }] }
    ui.state.errors.modelAvailability = new ApiError(status)
    let workspace = nodes(ui.renderModels()).find(node => node.type?.name === "ModelWorkspace")
    assert.equal(workspace.props.availabilityReadError, forbidden ? null : `HTTP ${status}`)
    assert.equal(workspace.props.availabilityByModel.size, 0)
    workspace.props.onOpenAvailability("allowed")
    const dialog = nodes(ui.renderModels()).find(node => node.type === "ModelAvailabilityDialog")
    assert.equal(dialog.props.readForbidden, forbidden)
    assert.equal(dialog.props.readError, !forbidden)
  }
})

test("ordinary model details use the live self API and select the exact model without mixing usage", () => {
  const ui = harness({ id: "account-a", role: "member", email: "login@example.test",
    governance_user_id: "person-own", menu_permissions: [] })
  ui.state.data.usage = { models: [
    { model_id: "other-model", model_name: "Same name", totals: { total_tokens: 999, requests: 99 } },
    { model_id: "model-own", model_name: "Same name", totals: { total_tokens: 18, requests: 4,
      input_tokens: 14, output_tokens: 4, cache_read_tokens: 0, cache_write_tokens: 0,
      error_rate: 75, average_latency_ms: 120, estimated_cost_usd: 0.0000285, cost_state: "partial" } },
  ] }
  const tree = ui.renderPersonalModel({ id: "model-own" })
  assert.deepEqual(ui.state.calls.map(call => call.name), ["usage"])
  assert.equal(ui.state.calls[0].args.length, 3)
  assert.deepEqual(Array.from(ui.state.queries[0].queryKey.slice(0, 3)), ["user-settings", "account-a", "usage"])
  const metrics = new Map(nodes(tree).filter(node => node.type?.name === "Metric").map(node => [node.props.name, node.props.value]))
  assert.equal(metrics.get("total_tokens"), "18")
  assert.equal(metrics.get("total_requests"), "4")
  assert.equal(metrics.get("estimated_cost"), "$0.0000285")
  assert.ok(nodes(tree).some(node => node.type === "p" && node.props.children === "部分用量尚未计价"))
  ui.state.user = { id: "another-account", role: "member" }
  ui.renderPersonalModel({ id: "model-own" })
  assert.equal(ui.state.queries[0].queryKey[1], "another-account")
})

test("personal model details distinguish empty usage from read failures", () => {
  const ui = harness()
  ui.state.data.usage = { models: [{ model_id: "other-model", totals: { total_tokens: 999 } }] }
  let tree = nodes(ui.renderPersonalModel({ id: "model-own" }))
  assert.ok(tree.some(node => node.props?.className === "application-card-empty"))
  assert.equal(tree.some(node => node.type?.name === "Metric"), false)
  ui.state.errors.usage = new Error("Read failed")
  tree = nodes(ui.renderPersonalModel({ id: "model-own" }))
  assert.ok(tree.some(node => node.type?.name === "ReadState" && node.props.failed))
  assert.equal(tree.some(node => node.props?.className === "application-card-empty"), false)
})

test("model details reuse the same page while selecting the appropriate reader", () => {
  const ui = harness({ id: "ordinary", role: "member", menu_permissions: [] })
  const registry = { models: [{ id: "model-own" }], runtimes: [] }
  let tree = nodes(ui.detail.ModelUsageDetail({ modelId: "model-own", registry, onToggleSidebar() {} }))
  assert.ok(tree.some(node => node.type === ui.detail.PersonalModelUsageContent))
  assert.equal(tree.some(node => node.type === ui.detail.ModelUsageContent), false)
  ui.state.user = { id: "manager", role: "member", menu_permissions: ["models"] }
  tree = nodes(ui.detail.ModelUsageDetail({ modelId: "model-own", registry, onToggleSidebar() {} }))
  assert.ok(tree.some(node => node.type === ui.detail.ModelUsageContent))
  assert.equal(tree.some(node => node.type === ui.detail.PersonalModelUsageContent), false)
})

test("existing management model statistics keep their configured scope", () => {
  const ui = harness({ id: "manager", role: "member", email: "manager@example.test",
    menu_permissions: ["models"] })
  ui.detail.ModelUsageContent({ model: { id: "model-own" }, registry: { runtimes: [] } })
  for (const query of ui.state.queries) {
    assert.equal(query.queryKey[3].user_id, undefined)
    assert.equal(query.queryKey[3].model_id, "model-own")
  }
})

test("existing model rows hide management controls for ordinary readers", () => {
  const ui = harness()
  for (const [canManage, readOnly] of [[false, false], [false, true], [true, false], [true, true]]) {
    let opened = 0
    const onOpenAvailability = () => { opened++ }
    const tree = nodes(ui.models.ModelRow({ readOnly, canManage, onOpenAvailability, availabilityLoading: false, model: { id: "allowed", model_key: "test", display_name: "Test", capabilities: [] }, target: { gateways: [] }, publication: null, canRotateCredential: true }))
    assert.equal(tree.some(node => node.props?.className === "model-edit-action"), canManage && !readOnly)
    assert.equal(tree.some(node => node.props?.className === "model-delete-action"), canManage && !readOnly)
    assert.equal(tree.some(node => node.props?.className === "model-credential-action"), canManage && !readOnly)
    assert.equal(tree.some(node => node.props?.className?.split(" ").includes("model-name-link")), true)
    const status = tree.find(node => node.type === "ModelAvailabilityStatus")
    assert.ok(status)
    if (readOnly) {
      assert.equal(status.props.loading, false)
      assert.equal(status.props.readback, undefined)
      assert.equal(status.props.onOpen, undefined)
    } else {
      status.props.onOpen()
      assert.equal(opened, 1)
    }
  }
})

test("personal period, granularity and refresh retain the current user cache boundary", () => {
  const ui = harness()
  let tree = ui.renderUsage()
  nodes(tree).find(node => node.type === "MonthPicker").props.onChange("2026-10")
  tree = ui.renderUsage()
  nodes(tree).find(node => node.type === "button" && node.props.children === "\u5c0f\u65f6").props.onClick()
  tree = ui.renderUsage()
  assert.deepEqual(ui.state.calls.map(call => call.args[0]), ["2026-10", "2026-10"])
  assert.equal(ui.state.calls[1].args[1], "hour")
  nodes(tree).find(node => node.type === "Button" && node.props["aria-label"] === "\u5237\u65b0\u4e2a\u4eba\u7528\u91cf").props.onClick()
  assert.deepEqual(Array.from(ui.state.invalidated[0].queryKey), ["user-settings", "me"])
  ui.state.user = { id: "different-user", role: "member" }
  ui.renderUsage()
  for (const query of ui.state.queries) assert.equal(query.queryKey[1], "different-user")
})

test("account settings no longer requests usage or budget and preserves the profile entry", () => {
  const ui = harness()
  const tree = ui.renderAccount()
  assert.deepEqual(ui.state.calls.map(call => call.name), ["account", "models"])
  assert.ok(nodes(tree).some(node => node.type === "ProfileEditor"))
})

test("personal query failures are passed to the shared error view rather than rendered as empty success", () => {
  const ui = harness()
  ui.state.errors.budget = new Error("Budget unavailable")
  ui.state.errors.usage = new Error("Usage unavailable")
  const states = nodes(ui.renderUsage()).filter(node => node.type === ui.account.DataState)
  assert.equal(states[0].props.error, ui.state.errors.budget)
  assert.equal(states[1].props.error, ui.state.errors.usage)
  for (const view of states) {
    assert.ok(nodes(ui.account.DataState(view.props)).some(node => node.props?.role === "alert"))
  }
})

test("budget summary keeps three cards and the first card's usage, quota and progress", () => {
  for (const allocated of [false, true]) {
    const ui = harness()
    const budget = {
      budget_mode: "tokens", token_limit: allocated ? 100 : null, used_tokens: 18,
      remaining_tokens: allocated ? 82 : null, forecast_tokens: 19,
      usage_percent: allocated ? 18 : null, status: allocated ? "healthy" : "unallocated",
      enforcement_mode: allocated ? "block" : "audit", enforcement_department_id: "department",
      period_end: "2026-12-01",
    }
    const tree = nodes(ui.account.BudgetSummary({ budget }))
    const kpis = tree.find(node => node.props?.className === "user-settings-kpis budget-kpis")
    const cards = Array.from(kpis.props.children)
    assert.deepEqual(cards.map(card => nodes(card).find(node => node.props?.className === "user-settings-kpi-label").props.children[0]),
      ["已使用", "剩余额度", "月底预测"])
    assert.equal(cards[0].props.className, "budget-usage-overview")
    const amount = nodes(cards[0]).find(node => node.props?.className === "budget-usage-value")
    assert.equal(nodes(amount).find(node => node.type === "strong").props.children, "18")
    assert.equal(nodes(amount).find(node => node.type === "span").props.children.join(""),
      allocated ? "/ 100 Token" : "/ 未分配 Token")
    assert.equal(tree.some(node => node.props?.className === "user-settings-budget-status"), false)
    const policy = tree.find(node => node.type === "PopoverContent")
    assert.ok(policy)
    assert.equal(nodes(policy).find(node => node.type === "p").props.children,
      allocated ? "\u8d85\u8fc7\u9884\u7b97\u65f6\u4f1a\u62e6\u622a\u8c03\u7528\u3002"
        : "\u8d85\u8fc7\u9884\u7b97\u53ea\u8bb0\u5f55\u7528\u91cf\uff0c\u4e0d\u4f1a\u62e6\u622a\u8c03\u7528\u3002")
    const progress = tree.find(node => node.props?.role === "progressbar")
    assert.equal(Boolean(progress), allocated)
    if (allocated) {
      assert.ok(nodes(cards[0]).includes(progress))
      assert.equal(progress.props["aria-valuenow"], 18)
    } else {
      const unknown = nodes(cards[0]).find(node => node.props?.className === "budget-progress-track")
      assert.equal(unknown.props["aria-valuenow"], undefined)
      assert.equal(unknown.props["aria-label"], undefined)
      assert.equal(nodes(unknown).some(node => node.type === "i"), false)
    }
  }
})

test("budget overview shows full token counts and the selected period reset date", () => {
  const ui = harness()
  const tree = nodes(ui.account.BudgetSummary({ budget: {
    budget_mode: "tokens", token_limit: 1_000_000, used_tokens: 895_925,
    remaining_tokens: 104_075, forecast_tokens: 960_000, usage_percent: 89.5925,
    status: "warning", enforcement_mode: "audit", period_end: "2026-12-01",
  } }))
  const amount = tree.find(node => node.props?.className === "budget-usage-value")
  assert.equal(nodes(amount).find(node => node.type === "strong").props.children, "895,925")
  assert.equal(nodes(amount).find(node => node.type === "span").props.children.join(""), "/ 1,000,000 Token")
  assert.equal(tree.find(node => node.props?.role === "progressbar").props["aria-valuenow"], 89.5925)
  const reset = nodes(tree.find(node => node.props?.className === "budget-reset"))
  assert.ok(reset.some(node => node.type === "span" && node.props.children === "in 2 days"))
  assert.equal(reset.find(node => node.type === "time").props.dateTime, "2026-12-01")
  assert.equal(reset.find(node => node.type === "time").props.children, "Dec 1, 2026")
})

test("budget overview preserves unknown USD amounts and caps only the visual over-budget progress", () => {
  const ui = harness()
  for (const available of [false, true]) {
    const tree = nodes(ui.account.BudgetSummary({ budget: {
      budget_mode: "usd", usd_limit: "100.00", used_usd: "150.25",
      remaining_usd: "0", forecast_usd: null, usd_cost_available: available,
      usage_percent: available ? 150.25 : null, status: available ? "exceeded" : "unverified",
      enforcement_mode: "block", period_end: "2026-12-01",
    } }))
    const amount = tree.find(node => node.props?.className === "budget-usage-value")
    assert.equal(nodes(amount).find(node => node.type === "strong").props.children, available ? "$150.25" : "--")
    assert.equal(nodes(amount).find(node => node.type === "span").props.children.join(""), "/ $100.00 USD")
    if (available) {
      const progress = tree.find(node => node.props?.role === "progressbar")
      assert.equal(progress.props["aria-valuenow"], 100)
      assert.equal(nodes(progress).find(node => node.type === "i").props.style.width, "100%")
    } else {
      assert.equal(tree.some(node => node.props?.role === "progressbar"), false)
      assert.ok(tree.some(node => node.type === "p" && node.props.children === "部分用量尚未计价"))
    }
  }
})

test("historical budget periods show their end date without a future reset countdown", () => {
  const ui = harness()
  const tree = nodes(ui.account.BudgetSummary({ budget: {
    budget_mode: "tokens", token_limit: null, used_tokens: 52,
    remaining_tokens: null, forecast_tokens: 52, usage_percent: null,
    status: "unallocated", enforcement_mode: "audit", period_end: "2026-11-01",
  } }))
  const reset = nodes(tree.find(node => node.props?.className === "budget-reset"))
  assert.ok(reset.some(node => node.type === "span" && node.props.children === "周期已结束"))
  assert.equal(reset.filter(node => node.type === "span").length, 1)
  assert.equal(reset.find(node => node.type === "time").props.children, "Nov 1, 2026")
})

test("normal usage hides generated timestamps while failed refreshes preserve stale data evidence", () => {
  const ui = harness()
  ui.state.data.budget = { generated_at: "2026-11-28T12:31:00Z" }
  ui.state.data.usage = { generated_at: "2026-11-28T12:32:00Z" }
  let views = nodes(ui.renderUsage()).filter(node => node.type === ui.account.DataState)
  for (const view of views) {
    assert.equal(view.props.updatedAt, undefined)
    assert.equal(nodes(ui.account.DataState(view.props)).some(node => node.type === "time"), false)
  }
  ui.state.errors.budget = new Error("Budget unavailable")
  views = nodes(ui.renderUsage()).filter(node => node.type === ui.account.DataState)
  assert.equal(views[0].props.updatedAt, ui.state.data.budget.generated_at)
  const stale = nodes(ui.account.DataState(views[0].props))
  assert.ok(stale.some(node => node.props?.role === "alert"))
  assert.ok(stale.some(node => node.type === "time"))
  assert.ok(stale.some(node => node.type === ui.account.BudgetSummary))
})
