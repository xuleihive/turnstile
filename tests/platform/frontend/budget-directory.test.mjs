import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createRequire, registerHooks, stripTypeScriptTypes } from "node:module"
import test from "node:test"
import { fileURLToPath, pathToFileURL } from "node:url"
import vm from "node:vm"

// Node's type-stripping runner does not resolve Vite's extensionless TS imports.
registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier === "./directory-visibility" ? `${specifier}.ts` : specifier, context)
  },
})
const {
  budgetDirectoryItems, budgetNavigationContext, budgetScopeDepartments, budgetScopeTeams, filterBudgetPeople,
  readDepartmentBudgetPeople, readTeamBudgetMembers, selectedBudgetDepartment,
} = await import("../../../frontend/src/lib/budget-directory.ts")
const {
  confirmDirectoryLeave, DIRECTORY_BEFORE_LEAVE_EVENT, FINOPS_NAVIGATE_EVENT, navigateOrganizationPage, organizationPageUrl,
} = await import("../../../frontend/src/lib/navigation.ts")

const frontendRequire = createRequire(new URL("../../../frontend/package.json", import.meta.url))
const { rolldown } = await import(pathToFileURL(frontendRequire.resolve("rolldown")).href)
const pageEntry = fileURLToPath(new URL("../../../frontend/src/data-sources/apim/pages/budget-page.tsx", import.meta.url))
const pageBundle = await rolldown({ input: pageEntry, external: id => id !== pageEntry,
  treeshake: false, transform: { jsx: { runtime: "automatic" } } })
let pageCode
try { pageCode = (await pageBundle.generate({ format: "cjs" })).output[0].code }
finally { await pageBundle.close() }

function budgetComponents(people = []) {
  const module = { exports: {} }
  const components = new Proxy({}, { get: (_target, name) => `unit-${String(name).toLowerCase()}` })
  vm.runInNewContext(`${pageCode}\nmodule.exports.BudgetKpis = BudgetKpis; module.exports.PeopleBudgetWorkspace = PeopleBudgetWorkspace`, {
    module, exports: module.exports, Intl, Date, Set, Map,
    require: name => {
      if (["react", "react/jsx-runtime"].includes(name)) return frontendRequire(name)
      if (name === "@tanstack/react-query") return {
        useQueryClient: () => ({}),
        useMutation: () => ({ reset() {}, isPending: false }),
        useQuery: options => ({ data: options.queryKey[0] === "finops"
          ? { items: people, departments: [] } : undefined }),
      }
      if (name === "../../../locales/index") return {
        getIntlLocale: () => "en-US", useLocale: () => ({ locale: "en" }),
      }
      if (name === "../../../lib/budget-directory") return {
        filterBudgetPeople, selectedBudgetDepartment,
      }
      if (name === "lucide-react") return new Proxy({}, { get: () => () => null })
      return components
    },
  })
  return module.exports
}

function renderBudget(component, props) {
  return frontendRequire("react-dom/server").renderToStaticMarkup(
    frontendRequire("react").createElement(component, props),
  )
}

const directory = {
  organizations: [
    { id: "org", name: "Z enabled", status: "active" },
    { id: "archived", name: "A archived", status: "archived" },
  ],
  units: [
    { id: "dept-b", name: "B department", kind: "department", organization_id: "org", status: "active" },
    { id: "dept-a", name: "A archived dept", kind: "department", organization_id: "org", status: "inactive" },
    { id: "foreign", name: "Foreign", kind: "department", organization_id: "archived", status: "active" },
    { id: "team-b", name: "B team", kind: "team", organization_id: "org", parent_unit_id: "dept-b", status: "active" },
    { id: "team-a", name: "A archived team", kind: "team", organization_id: "org", parent_unit_id: "dept-b", status: "archived" },
    { id: "team-other", name: "Other team", kind: "team", organization_id: "org", parent_unit_id: "dept-a", status: "active" },
    { id: "foreign-team", name: "Foreign team", kind: "team", organization_id: "archived", parent_unit_id: "foreign", status: "active" },
  ],
}
const scope = (type, id, name, parent = null) => ({
  scope_type: type, scope_id: id, scope_name: name, parent_scope_id: parent,
  status: "exceeded", token_limit: 100, used_tokens: 123, remaining_tokens: -23,
  forecast_tokens: 123, unpriced_usage_count: 0,
})
const items = [
  scope("organization", "archived", "A archived"),
  scope("department", "foreign", "Foreign", "archived"),
  scope("organization", "org", "Z enabled"),
  scope("department", "dept-a", "A archived dept", "org"),
  scope("department", "dept-b", "B department", "org"),
]
const people = [
  { ...scope("user", "a@example.com", "Alice", "dept-b"), status: "healthy", model_policy_configured: true },
  { ...scope("user", "b@example.com", "Bob", "dept-a"), token_limit: null, status: "unallocated" },
  { ...scope("user", "c@example.com", "Carol", "dept-b"), status: "exceeded" },
]

test("organization and department links preserve their budget scope and month", () => {
  const organization = organizationPageUrl("http://localhost:5191/?page=organization-management&release=previous", {
    page: "budgets", organizationId: "org", period: "2026-10",
  })
  assert.equal(organization.searchParams.get("page"), "budgets")
  assert.equal(organization.searchParams.get("budget_period"), "2026-10")
  assert.equal(organization.searchParams.get("release"), "previous")
  assert.deepEqual(budgetNavigationContext(directory, organization.searchParams), {
    scope: { type: "organization", id: "org" }, teamId: "",
  })
  const department = organizationPageUrl(organization.href, {
    page: "budgets", organizationId: "org", unitId: "dept-b",
  })
  assert.deepEqual(budgetNavigationContext(directory, department.searchParams), {
    scope: { type: "department", id: "dept-b" }, teamId: "",
  })
  assert.equal(department.searchParams.get("budget_period"), "2026-10")
})

test("a cross-department team opens organization member budgets, never a team budget", () => {
  const budget = organizationPageUrl("http://localhost:5191/?page=organization-management", {
    page: "budgets", organizationId: "org", unitId: "team-b", period: "2026-11",
  })
  assert.deepEqual(budgetNavigationContext(directory, budget.searchParams), {
    scope: { type: "organization", id: "org" }, teamId: "team-b",
  })
  const back = organizationPageUrl(budget.href, {
    page: "organization-management", organizationId: "org", unitId: "team-b",
  })
  assert.equal(back.searchParams.get("directory_unit"), "team-b")
  assert.equal(back.searchParams.get("budget_period"), "2026-11")
  assert.deepEqual(budgetNavigationContext(directory, new URLSearchParams()), { scope: null, teamId: "" })
})

test("organization budget navigation honors unsaved directory changes before changing history", () => {
  const prior = globalThis.window
  const events = []
  const history = []
  let allowed = false
  globalThis.window = {
    location: { href: "http://localhost:5191/?page=organization-management" },
    history: { pushState: (_state, _title, url) => history.push(url.href) },
    dispatchEvent: event => { events.push(event.type); return event.type !== DIRECTORY_BEFORE_LEAVE_EVENT || allowed },
  }
  try {
    const target = { page: "budgets", organizationId: "org", unitId: "dept-b" }
    assert.equal(navigateOrganizationPage(target), false)
    assert.deepEqual(history, [])
    allowed = true
    assert.equal(navigateOrganizationPage(target), true)
    assert.deepEqual(events, [DIRECTORY_BEFORE_LEAVE_EVENT, DIRECTORY_BEFORE_LEAVE_EVENT, FINOPS_NAVIGATE_EVENT])
    assert.equal(new URL(history[0]).searchParams.get("directory_unit"), "dept-b")
  } finally {
    globalThis.window = prior
  }
})

const controlsEntry = fileURLToPath(new URL("../../../frontend/src/components/directory-controls.tsx", import.meta.url))
const controlsBundle = await rolldown({ input: controlsEntry, external: id => id !== controlsEntry,
  treeshake: false, transform: { jsx: { runtime: "automatic" } } })
let controlsCode
try { controlsCode = (await controlsBundle.generate({ format: "cjs" })).output[0].code }
finally { await controlsBundle.close() }

function leaveGuardView(dirty) {
  const events = new EventTarget()
  const slots = []
  const cleanups = []
  let cursor = 0
  let effects = true
  const module = { exports: {} }
  vm.runInNewContext(controlsCode, {
    module, exports: module.exports, CustomEvent,
    window: {
      addEventListener: events.addEventListener.bind(events),
      removeEventListener: events.removeEventListener.bind(events),
      confirm: () => { throw new Error("Native confirm must not be used") },
    },
    require: name => {
      if (name === "react") return {
        useState: initial => {
          const index = cursor++
          if (!(index in slots)) slots[index] = initial
          return [slots[index], value => { slots[index] = value }]
        },
        useEffect: callback => { if (effects) cleanups.push(callback()) },
      }
      if (name === "react/jsx-runtime") return frontendRequire(name)
      if (name === "../lib/navigation") return { DIRECTORY_BEFORE_LEAVE_EVENT, confirmDirectoryLeave }
      return new Proxy({}, { get: (_target, name) => `unit-${String(name)}` })
    },
  })
  const render = () => {
    cursor = 0
    const view = module.exports.useDirectoryLeaveGuard(dirty)
    effects = false
    return view
  }
  const nodes = value => Array.isArray(value) ? value.flatMap(nodes)
    : value && typeof value === "object" ? [value, ...nodes(value.props?.children)] : []
  return { events, render, nodes, dispose: () => cleanups.forEach(cleanup => cleanup?.()) }
}

test("directory confirmation forwards the nested backdrop option without changing ordinary dialogs", async () => {
  const entry = fileURLToPath(new URL("../../../frontend/src/components/ui/alert-dialog.tsx", import.meta.url))
  const bundle = await rolldown({ input: entry, external: id => id !== entry,
    treeshake: false, transform: { jsx: { runtime: "automatic" } } })
  let code
  try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
  const module = { exports: {} }
  vm.runInNewContext(code, {
    module, exports: module.exports,
    require: name => {
      if (name === "react" || name === "react/jsx-runtime") return frontendRequire(name)
      if (name === "@base-ui/react/alert-dialog") return frontendRequire(name)
      if (name === "../../lib/utils") return { cn: (...values) => values.filter(Boolean).join(" ") }
      if (name === "./button") return { Button: "button" }
      throw new Error(`Unexpected import ${name}`)
    },
  })
  const view = leaveGuardView(true)
  try {
    const confirmation = view.nodes(view.render().leaveDialog)
      .find(node => node.type === "unit-AlertDialogContent")
    const nested = module.exports.AlertDialogContent(confirmation.props).props.children[0]
    assert.equal(nested.type(nested.props).props.forceRender, true)
    let prevented = false
    nested.type(nested.props).props.onMouseDown({ preventDefault() { prevented = true } })
    assert.equal(prevented, true)
    const ordinary = module.exports.AlertDialogContent({}).props.children[0]
    assert.equal(ordinary.type(ordinary.props).props.forceRender, false)
    assert.equal(ordinary.type(ordinary.props).props.onMouseDown, undefined)
  } finally { view.dispose() }
})

test("platform confirmation defers navigation, cancellation keeps the draft, and discard proceeds", () => {
  const prior = globalThis.window
  const view = leaveGuardView(true)
  globalThis.window = { dispatchEvent: view.events.dispatchEvent.bind(view.events) }
  let navigations = 0
  try {
    view.render()
    assert.equal(confirmDirectoryLeave(() => { navigations++ }), false)
    assert.equal(navigations, 0)
    let dialog = view.render().leaveDialog
    assert.equal(dialog.props.open, true)
    dialog.props.onOpenChange(false)
    assert.equal(view.render().leaveDialog.props.open, false)
    assert.equal(navigations, 0)
    confirmDirectoryLeave(() => { navigations++ })
    dialog = view.render().leaveDialog
    view.nodes(dialog).find(node => node.type === "unit-AlertDialogAction").props.onClick()
    assert.equal(navigations, 1)
    assert.equal(view.render().leaveDialog.props.open, false)
  } finally {
    view.dispose()
    globalThis.window = prior
  }
})

test("clean editors navigate directly and dirty dialog closes preserve their specific warning", () => {
  const clean = leaveGuardView(false)
  let closed = 0
  const view = clean.render()
  view.confirmLeave(() => { closed++ })
  assert.equal(closed, 1)
  clean.dispose()
  const dirty = leaveGuardView(true)
  try {
    dirty.render().confirmLeave(() => { closed++ }, "组织已创建。退出不会删除组织，未完成的连接可稍后配置。")
    const dialog = dirty.render().leaveDialog
    assert.ok(dirty.nodes(dialog).some(node => String(node.props?.children).includes("退出不会删除组织")))
    assert.equal(closed, 1)
    dirty.nodes(dialog).find(node => node.type === "unit-AlertDialogAction").props.onClick()
    assert.equal(closed, 2)
  } finally { dirty.dispose() }
})

test("department editing recognizes Token and USD parent budgets, including zero limits", () => {
  const source = readFileSync(new URL("../../../frontend/src/data-sources/apim/pages/budget-page.tsx", import.meta.url), "utf8")
  const helper = source.slice(source.indexOf("function budgetLimit("), source.indexOf("function budgetUsdMetric("))
  const budgetLimit = new Function(`${stripTypeScriptTypes(helper)}; return budgetLimit`)()
  const parentCheck = source.match(/parentAllocated: ([^}\n]+) \}\)/g)
    .find(row => row.includes("organization"))
    .replace(/^parentAllocated: /, "").replace(/ \}\)$/, "")
  const parentAllocated = new Function("budgetLimit", "organization", `return ${parentCheck}`)
  for (const [parent, expected] of [
    [{ budget_mode: "tokens", token_limit: 100, usd_limit: null }, true],
    [{ budget_mode: "usd", token_limit: null, usd_limit: "100.00" }, true],
    [{ budget_mode: "tokens", token_limit: 0, usd_limit: null }, true],
    [{ budget_mode: "usd", token_limit: null, usd_limit: "0.00" }, true],
    [{ budget_mode: "tokens", token_limit: null, usd_limit: null }, false],
    [{ budget_mode: "usd", token_limit: null, usd_limit: null }, false],
    [{ token_limit: 100 }, true],
  ]) assert.equal(parentAllocated(budgetLimit, parent), expected, JSON.stringify(parent))
})

for (const [name, organizations, amount, assigned] of [
  ["USD only", [{ budget_mode: "usd", token_limit: null, usd_limit: "100.00" }], "$100.00", 1],
  ["USD zero", [{ budget_mode: "usd", token_limit: null, usd_limit: "0.00" }], "$0.00", 1],
  ["mixed units", [{ token_limit: 1000 }, { budget_mode: "usd", token_limit: null, usd_limit: "100.00" }], "1,000 Token / $100.00", 2],
  ["legacy Token", [{ token_limit: 1000 }], "1,000", 1],
  ["unallocated", [{ token_limit: null }], "未分配", 0],
]) {
  test(`organization budget KPI preserves upstream ${name} semantics`, () => {
    const { BudgetKpis } = budgetComponents()
    const markup = renderBudget(BudgetKpis, { data: {
      coverage: "department", risk_count: 0,
      items: organizations.map((row, i) => ({ ...scope("organization", `org-${i}`, "Org"), ...row })),
    } })
    assert.ok(markup.includes("可见部门预算"))
    assert.ok(markup.includes(amount), markup)
    assert.ok(markup.includes(`${assigned} 个组织已配置`), markup)
  })
}

test("selected department KPI uses its own budget without summing organization or sibling limits", () => {
  const { BudgetKpis } = budgetComponents()
  const department = { ...scope("department", "dept-b", "Engineering", "org"),
    token_limit: 300, used_tokens: 30, forecast_tokens: 90 }
  const markup = renderBudget(BudgetKpis, { data: {
    coverage: "global", risk_count: 0,
    items: [scope("organization", "org", "Org"), department,
      { ...scope("department", "dept-a", "Other", "org"), token_limit: 700 }],
  }, scope: department })
  for (const text of ["部门预算", "Engineering", ">300<", ">30<", ">270<", ">90<", "可见预算覆盖"])
    assert.ok(markup.includes(text), `${text}: ${markup}`)
  assert.ok(!markup.includes("个组织已配置"))
})

test("selected department retains unknown USD usage rather than displaying zero", () => {
  const { BudgetKpis } = budgetComponents()
  const department = { ...scope("department", "dept-b", "Engineering", "org"),
    budget_mode: "usd", token_limit: null, usd_limit: "20.00",
    used_usd: null, remaining_usd: null, forecast_usd: null }
  const markup = renderBudget(BudgetKpis, {
    data: { coverage: "global", risk_count: 0, items: [department] }, scope: department,
  })
  assert.ok(markup.includes("$20.00"))
  assert.ok(markup.includes("等待金额数据"))
  assert.ok(!markup.includes("$0.00"))
})

test("directory people preserve USD allocation, spent and remaining display", () => {
  const person = { ...people[0], budget_mode: "usd", token_limit: null, usd_limit: "20.00",
    used_tokens: 0, used_usd: "3.00", remaining_tokens: null, remaining_usd: "17.00",
    usage_percent: 15, warning_threshold_percent: 80, allowed_model_ids: [] }
  const { PeopleBudgetWorkspace } = budgetComponents([person])
  const markup = renderBudget(PeopleBudgetWorkspace, { period: "2026-10", canManage: false,
    departments: [], models: [], scope: { type: "department", id: "dept-b" },
    scopeName: "Department", teams: [], teamId: "", onTeamChange() {} })
  for (const text of ["1 预算已配置", "$20.00", "$3.000", "$17.00", "USD", "预警 80%"])
    assert.ok(markup.includes(text), `${text}: ${markup}`)
  assert.ok(!markup.includes("月度 Token 额度"))
})

test("directory people retain legacy Token allocation display", () => {
  const person = { ...people[0], token_limit: 1000, used_tokens: 100, remaining_tokens: 900,
    usage_percent: 10, warning_threshold_percent: 80, allowed_model_ids: [] }
  const { PeopleBudgetWorkspace } = budgetComponents([person])
  const markup = renderBudget(PeopleBudgetWorkspace, { period: "2026-10", canManage: false,
    departments: [], models: [], scope: { type: "department", id: "dept-b" },
    scopeName: "Department", teams: [], teamId: "", onTeamChange() {} })
  for (const text of ["1 预算已配置", "1,000", "900", "Token", "预警 80%"])
    assert.ok(markup.includes(text), `${text}: ${markup}`)
})

test("directory people do not render unknown USD usage as zero", () => {
  const person = { ...people[0], budget_mode: "usd", token_limit: null, usd_limit: "20.00",
    used_tokens: 0, used_usd: null, remaining_tokens: null, remaining_usd: null,
    usage_percent: null, status: "unverified", warning_threshold_percent: 80, allowed_model_ids: [] }
  const { PeopleBudgetWorkspace } = budgetComponents([person])
  const markup = renderBudget(PeopleBudgetWorkspace, { period: "2026-10", canManage: false,
    departments: [], models: [], scope: { type: "department", id: "dept-b" },
    scopeName: "Department", teams: [], teamId: "", onTeamChange() {} })
  assert.ok(markup.includes("1 预算已配置"))
  assert.ok(markup.includes("等待金额数据"))
  assert.ok(markup.includes("用量未验证"))
  assert.ok(!markup.includes("$0.000"))
})

test("archive display and sorting do not change any budget status, limit or attribution", () => {
  const frozen = Object.freeze(items.map(row => Object.freeze(row)))
  const before = structuredClone(frozen)
  const visible = budgetDirectoryItems(frozen, directory, true, "en")
  assert.deepEqual(visible.map(row => row.scope_id), ["dept-b", "org"])
  const all = budgetDirectoryItems(frozen, directory, false, "en")
  assert(all.findIndex(row => row.scope_id === "org") < all.findIndex(row => row.scope_id === "archived"))
  assert(all.findIndex(row => row.scope_id === "dept-b") < all.findIndex(row => row.scope_id === "dept-a"))
  for (const row of all) {
    const original = items.find(item => item.scope_id === row.scope_id)
    for (const key of Object.keys(original)) assert.deepEqual(row[key], original[key])
  }
  assert.deepEqual(frozen, before)
})

test("organization and department scope lists keep the original primary budget hierarchy", () => {
  assert.deepEqual(budgetScopeDepartments(items, { type: "organization", id: "org" }).map(row => row.scope_id),
    ["dept-a", "dept-b"])
  assert.deepEqual(budgetScopeDepartments(items, { type: "department", id: "dept-b" }).map(row => row.scope_id),
    ["dept-b"])
  assert.deepEqual(budgetScopeTeams(directory, { type: "department", id: "dept-b" }, true, "en").map(row => row.id),
    ["team-b"])
  assert.deepEqual(budgetScopeTeams(directory, { type: "department", id: "dept-b" }, false, "en").map(row => row.id),
    ["team-b", "team-a"])
  assert.deepEqual(budgetScopeTeams(directory, { type: "organization", id: "org" }, true, "en").map(row => row.id),
    ["team-b", "team-other"])
})

test("team intersection, name/email search and budget filters do not change user records", () => {
  assert.deepEqual(filterBudgetPeople(people, "", "all", null, "en"), people)
  assert.deepEqual(filterBudgetPeople(people, "", "all", new Set(["b@example.com"]), "en"), [people[1]])
  assert.deepEqual(filterBudgetPeople(people, "c@example", "all", null, "en"), [people[2]])
  assert.deepEqual(filterBudgetPeople(people, "ALICE", "healthy", null, "en"), [people[0]])
  assert.deepEqual(filterBudgetPeople(people, "", "assigned", null, "en"), [people[0], people[2]])
  assert.deepEqual(filterBudgetPeople(people, "", "all", new Set(), "en"), [])
})

test("assigned people filtering recognizes USD budgets without changing directory scope", () => {
  const usd = { ...people[0], scope_id: "usd", budget_mode: "usd", token_limit: null, usd_limit: "20.00" }
  const zero = { ...usd, scope_id: "zero", usd_limit: "0.00" }
  const absent = { ...usd, scope_id: "absent", usd_limit: null, status: "unallocated" }
  const all = [...people, usd, zero, absent]
  assert.deepEqual(new Set(filterBudgetPeople(all, "", "assigned", null, "en").map(row => row.scope_id)),
    new Set([people[0].scope_id, people[2].scope_id, "usd", "zero"]))
  assert.deepEqual(filterBudgetPeople(all, "", "assigned", new Set(["usd"]), "en"), [usd])
  assert.deepEqual(new Set(filterBudgetPeople(all, "", "unallocated", null, "en").map(row => row.scope_id)),
    new Set([people[1].scope_id, "absent"]))
})

test("bulk editing resolves only one unchanged primary department", () => {
  assert.equal(selectedBudgetDepartment(people, new Set(["a@example.com", "c@example.com"])), "dept-b")
  assert.equal(selectedBudgetDepartment(people, new Set(["a@example.com", "b@example.com"])), null)
  assert.equal(selectedBudgetDepartment(people, new Set(["missing"])), null)
  assert.equal(selectedBudgetDepartment(people, new Set()), null)
})

test("organization read aggregation loads all pages without inventing write requests", async () => {
  const calls = []
  const result = await readDepartmentBudgetPeople(["dept-b", "dept-a"], async (id, offset, limit) => {
    calls.push([id, offset, limit])
    return {
      department_id: id, department_token_limit: 1000, department_available_tokens: 500,
      total: id === "dept-b" ? 201 : 1,
      items: id === "dept-b" ? Array.from({ length: offset === 0 ? 200 : 1 }, (_, i) =>
        scope("user", `person-${offset + i}`, `Person ${offset + i}`, id)) : [people[1]],
    }
  })
  assert.equal(result.items.length, 202)
  assert.deepEqual(calls, [["dept-b", 0, 200], ["dept-a", 0, 200], ["dept-b", 200, 200]])
  assert.equal(result.departments[0].department_token_limit, 1000)
  await assert.rejects(readDepartmentBudgetPeople(["dept"], async () => ({ total: 1, items: [] })), /变更/)
})

test("team membership pagination collects every governance ID and rejects repeated cursors", async () => {
  const ids = await readTeamBudgetMembers(async cursor => ({
    items: [{ governance_user_id: cursor ? "b@example.com" : "a@example.com" }],
    next_cursor: cursor ? null : "50",
  }))
  assert.deepEqual([...ids], ["a@example.com", "b@example.com"])
  await assert.rejects(readTeamBudgetMembers(async () => ({
    items: [], next_cursor: "50",
  })), /变更/)
})
