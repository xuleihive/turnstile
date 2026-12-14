import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createRequire } from "node:module"
import test from "node:test"
import { fileURLToPath } from "node:url"
import { runInNewContext } from "node:vm"

const require = createRequire(new URL("../../../frontend/package.json", import.meta.url))
const { rolldown } = await import(require.resolve("rolldown"))
const primitives = new Proxy({}, { get: (_target, name) => String(name) })
const hooks = {
  useState: initial => [typeof initial === "function" ? initial() : initial, () => {}],
  useMemo: callback => callback(),
  useEffect() {},
  useRef: current => ({ current }),
  useId: () => `business-test-${nextId++}`,
}
let nextId = 0

async function load(path, expose = [], imports = {}) {
  const entry = fileURLToPath(new URL(`../../../frontend/src/${path}`, import.meta.url))
  const bundle = await rolldown({
    input: entry, external: id => id !== entry, treeshake: false,
    transform: { jsx: { runtime: "automatic" }, define: { "import.meta.hot": "undefined" } },
    plugins: expose.length ? [{ name: "test-exports", load(id) {
      if (id === entry) return `${readFileSync(entry, "utf8")}\nexport { ${expose.join(", ")} }`
    } }] : [],
  })
  const exports = {}
  try {
    const code = (await bundle.generate({ format: "cjs" })).output[0].code
    runInNewContext(code, {
      exports, document, Node: { TEXT_NODE: 3 }, MutationObserver: class {
        observe() {}
        disconnect() {}
      },
      require: name => imports[name] ?? (name === "react/jsx-runtime" ? require(name)
        : name === "react" ? { ...require("react"), ...hooks }
        : name.includes("locales") ? { getIntlLocale: () => "en-US", useLocale: () => ({ locale: "en" }) }
        : name === "@tanstack/react-query" ? {
          useMutation: () => ({ isPending: false }), useQueryClient: () => ({}),
          useQuery: () => ({ data: { organizations: [], departments: [], users: [] } }),
        } : name.endsWith("/queries") ? { finopsQueries: new Proxy({}, { get: () => () => ({}) }) }
        : primitives),
    })
  } finally { await bundle.close() }
  return exports
}

class Element {
  constructor(tag, props = {}, parent = null) {
    this.tag = tag
    this.parentElement = parent
    this.childNodes = []
    this.attributes = new Map(Object.entries(props).filter(([key, value]) =>
      key !== "children" && key !== "render" && value != null && value !== false && typeof value !== "function")
      .map(([key, value]) => [key, value === true ? "" : String(value)]))
    this.classes = new Set(String(props.className ?? "").split(/\s+/))
    this.classList = { add: name => this.classes.add(name) }
  }
  get textContent() { return this.childNodes.map(child => child.textContent).join("") }
  get isConnected() { return true }
  getAttribute(name) { return this.attributes.get(name) ?? null }
  setAttribute(name, value) { this.attributes.set(name, value) }
  matches(selector) {
    return selector === "*" || selector === this.tag
      || selector === "[data-no-localize]" && this.attributes.has("data-no-localize")
      || selector.startsWith(".") && this.classes.has(selector.slice(1))
  }
  closest(selectors) {
    if (selectors.split(",").some(selector => this.matches(selector.trim()))) return this
    return this.parentElement?.closest(selectors) ?? null
  }
  querySelectorAll(selectors) {
    return this.childNodes.filter(child => child instanceof Element).flatMap(child =>
      [...(selectors.split(",").some(selector => child.matches(selector.trim())) ? [child] : []),
        ...child.querySelectorAll(selectors)])
  }
}

const document = { title: "组织", body: null, createElement: () => ({ getContext: () => null }) }
async function englishCatalog() {
  const bundle = await rolldown({ input: fileURLToPath(new URL("../../../frontend/src/locales/en.ts", import.meta.url)) })
  try {
    const exports = {}
    runInNewContext((await bundle.generate({ format: "cjs" })).output[0].code, { exports })
    return exports.translateToEnglish
  } finally { await bundle.close() }
}
const translate = await englishCatalog()
const { startPhraseConversion } = await load("locales/provider.tsx", ["startPhraseConversion"])
const shared = await load("data-sources/apim/pages/dashboard-shared.tsx")
const filters = await load("components/finops/filter-menu-field.tsx")
const applications = await load("pages/applications-page.tsx", [
  "ApplicationBudgetDialog", "ApplicationOrganizationDialog", "ApplicationModelAccessDialog",
])
const budgets = await load("data-sources/apim/pages/budget-page.tsx", ["BudgetHistory", "BudgetRiskPanel", "BudgetRow", "BudgetProgress"])
const copilotBudgets = await load("data-sources/github-copilot/pages/budget-page.tsx", ["ReviewDialog", "CostCenterReviewDialog"])
const traces = await load("data-sources/apim/pages/dashboard-page.tsx", ["TraceFacts", "Kpi"])
const tooltips = await load("components/finops/chart-tooltip.tsx")
const legends = await load("components/finops/chart-legend.tsx")
const charts = await load("components/charts/chart-card.tsx", ["ChartBody", "CategoryAxisTick"])
const graphContext = {
  projection: {
    gateways: [{ id: "gateway", name: "发布网关（复核）", apimName: "组织网关", entry: { deployment: { id: "gateway" } } }],
    connections: [{ id: "connection", name: "模型连接（复核）", gatewayId: "gateway", runtime: null,
      models: [{ id: "model", display_name: "人员团队应用模型（复核）", capabilities: [], enabled: true }] }],
  },
  selection: null,
}
const graph = await load("components/model-management/model-inventory-graph.tsx",
  ["GatewayNode", "ConnectionNode", "ModelNode"], {
    react: { ...require("react"), ...hooks, useContext: () => graphContext },
    "../brand-logos": { ApimLogo: "svg", ProviderBrandLogo: "svg", providerBrandLabel: () => "Provider" },
    "./model-vendor-select": { modelVendorFromMetadata: () => "generic", ModelVendorLogo: "svg" },
  })
const directory = await load("components/directory-controls.tsx")
const tooltipParts = Object.fromEntries(["Provider", "Root", "Trigger", "Portal", "Positioner", "Popup"]
  .map(name => [name, `Tooltip${name}`]))
const organization = await load("pages/organization-management-page.tsx", ["MenuGroupTags"], {
  "../api/auth": { menuPermissionGroupNames: { user: "普通用户", department_admin: "部门管理员" } },
  "@base-ui/react/tooltip": { Tooltip: tooltipParts },
})
const invitations = await load("pages/user-invitation-dialog.tsx")

function render(value, parent) {
  if (Array.isArray(value)) { value.forEach(child => render(child, parent)); return }
  if (value == null || typeof value === "boolean") return
  if (typeof value !== "object") {
    parent.childNodes.push({ nodeType: 3, data: String(value), parentElement: parent, childNodes: [],
      get textContent() { return this.data }, get isConnected() { return true } })
    return
  }
  if (typeof value.type === "function") { render(value.type(value.props), parent); return }
  if (typeof value.type === "symbol") { render(value.props.children, parent); return }
  const element = new Element(value.type, value.props, parent)
  element.reactKey = value.key
  parent.childNodes.push(element)
  render(value.props.render, element)
  render(value.props.children, element)
}

function retainReactNodes(previous, next) {
  if (!(previous instanceof Element) || !(next instanceof Element)
    || previous.tag !== next.tag || previous.reactKey !== next.reactKey) return
  if (previous.getAttribute("className") === next.getAttribute("className")
    && previous.classes.has("ignore-opencc")) next.classes.add("ignore-opencc")
  next.childNodes.forEach((child, index) => retainReactNodes(previous.childNodes[index], child))
}

async function inEnglish(tree, names, fixed = [], previous) {
  const body = new Element("body")
  render(tree, body)
  if (previous) retainReactNodes(previous, body)
  document.body = body
  const texts = []
  const visit = node => {
    if (node.nodeType === 3) texts.push([node, node.data])
    else node.childNodes.forEach(visit)
  }
  visit(body)
  const attributes = body.querySelectorAll("*").flatMap(element =>
    [...element.attributes].map(([key, value]) => [element, key, value]))
  await startPhraseConversion(body, () => false, "en", async () => ({ translate }))
  for (const name of names) {
    const originals = texts.filter(([, value]) => value.includes(name))
    assert.ok(originals.length || attributes.some(([, , value]) => value.includes(name)),
      `Business value was not rendered: ${name}`)
    for (const [node, original] of originals) assert.ok(node.data.includes(name), `${original} became ${node.data}`)
    for (const [element, key, original] of attributes.filter(([, , value]) => value.includes(name))) {
      assert.ok(element.getAttribute(key).includes(name), `${key}: ${original} became ${element.getAttribute(key)}`)
    }
  }
  for (const label of fixed) {
    assert.notEqual(translate(label), label)
    assert.ok(body.textContent.includes(translate(label)), `Fixed copy did not translate: ${label}`)
    for (const [node, original] of texts.filter(([, value]) => value.includes(label))) {
      assert.ok(node.data.includes(translate(label)), `Fixed copy stayed local: ${original} became ${node.data}`)
    }
  }
  return body
}

const parsedSources = new Map()
async function fragment(path, matches, values, globals = {}) {
  if (!parsedSources.has(path)) {
    const source = readFileSync(new URL(`../../../frontend/src/${path}`, import.meta.url), "utf8")
    const { parse } = await import(require.resolve("rolldown/utils"))
    parsedSources.set(path, { source, program: (await parse(path, source)).program })
  }
  const { source, program } = parsedSources.get(path)
  const nodes = []
  function visit(node) {
    if (!node || typeof node !== "object") return
    if (node.type === "JSXElement" && matches(source.slice(node.start, node.end), node)) nodes.push(node)
    for (const value of Object.values(node)) {
      if (Array.isArray(value)) value.forEach(visit)
      else if (value && typeof value === "object") visit(value)
    }
  }
  visit(program)
  assert.equal(nodes.length, 1, `${path}: expected one actual JSX renderer, found ${nodes.length}`)
  const entry = "\0business-data-fragment.tsx"
  const code = `export function Fragment({${Object.keys(values).join(",")}}) { return ${source.slice(nodes[0].start, nodes[0].end)} }`
  const bundle = await rolldown({
    input: entry, external: value => value === "react/jsx-runtime", transform: { jsx: { runtime: "automatic" } },
    plugins: [{ name: "actual-business-data-renderer", resolveId: value => value === entry ? entry : null,
      load: value => value === entry ? code : null }],
  })
  const imports = Object.fromEntries(program.body.filter(node => node.type === "ImportDeclaration")
    .flatMap(node => node.specifiers.map(specifier => [specifier.local.name, specifier.local.name])))
  const exports = {}
  try {
    runInNewContext((await bundle.generate({ format: "cjs" })).output[0].code, {
      exports, require, ...imports, ...globals,
    })
  } finally { await bundle.close() }
  return exports.Fragment(values)
}

function assertAccessible(body, businessName, fixedLabel) {
  const nodes = body.querySelectorAll("*")
  const controls = nodes.filter(node => node.getAttribute("aria-label")?.includes(businessName)
    || node.getAttribute("aria-labelledby")?.split(" ").some(id =>
      nodes.find(label => label.getAttribute("id") === id)?.textContent.includes(businessName)))
  assert.ok(controls.length, `Missing accessible business identity ${businessName}`)
  const labels = controls.map(control => {
    const value = control.getAttribute("aria-label") ?? control.getAttribute("aria-labelledby")
      .split(" ").map(id => {
        const label = nodes.find(node => node.getAttribute("id") === id)
        assert.ok(label, `Missing referenced label ${id}`)
        return label.textContent
      }).join(" ")
    return value
  })
  assert.ok(labels.some(value => value.includes(businessName) && value.includes(translate(fixedLabel))), labels.join("; "))
}

const names = ["人员发布团队（复核）", "组织应用模型（复核）"]

test("English invocation selectors preserve business options, current values and titles", async () => {
  await inEnglish(shared.FilterSelect({
    label: "部门", value: "one", items: names.map((name, index) => ({ id: index ? "two" : "one", name })),
    onChange() {},
  }), names, ["部门", "全部"])
})

test("English dashboard filters preserve business labels while time and status labels translate", async () => {
  await inEnglish(filters.FilterMenuField({
    label: "部门", icon: "svg", value: "one", showLabel: true, localizeOptions: false,
    options: names.map((label, index) => ({ value: index ? "two" : "one", label })), onChange() {},
  }), names, ["部门", "全部"])
  await inEnglish(filters.FilterMenuField({
    label: "时间范围", icon: "svg", value: "month", options: [{ value: "month", label: "本月" }], onChange() {},
  }), [], ["时间范围", "本月", "全部"])
})

test("English application dialogs preserve the user-entered application name", async () => {
  const application = { id: "app", display_name: names[0], budget: null, allowed_model_ids: [] }
  for (const name of ["ApplicationBudgetDialog", "ApplicationOrganizationDialog", "ApplicationModelAccessDialog"]) {
    await inEnglish(applications[name]({ application, models: [], open: true, onOpenChange() {}, onClose() {} }),
      [names[0]], ["取消"])
  }
})

test("English budget history and risks preserve organization, department and person names", async () => {
  const history = [
    { id: "enforcement", event_type: "enforcement", department_name: names[0], previous_mode: "audit", new_mode: "block" },
    { id: "budget", event_type: "budget", action: "removed", scope_type: "organization", scope_name: names[1] },
  ].map(event => ({ ...event, changed_at: "2026-12-14T00:00:00Z", changed_by: "owner" }))
  await inEnglish(budgets.BudgetHistory({ data: { history }, models: [] }), names, ["预算与模型变更"])
  await inEnglish(budgets.BudgetRiskPanel({ data: { risk_count: 1, risk_items: [
    { scope_id: "department", scope_type: "department", scope_name: names[0], status: "exceeded", usage_percent: 110 },
  ] } }), [names[0]], ["预算风险"])
})

test("English review dialogs preserve user-written reasons and translate fixed review controls", async () => {
  const reason = "发版验证：人员恢复后加入核心验收团队，发布模型应用（复核）"
  const request = { id: "request", reason, github_login: "user", organization: names[0],
    cost_center_name: names[0], requested_amount_usd: 10 }
  for (const component of ["ReviewDialog", "CostCenterReviewDialog"]) {
    await inEnglish(copilotBudgets[component]({ request, writeEnabled: false, onClose() {} }),
      [reason, names[0]], [component === "ReviewDialog" ? "审核 Copilot 预算" : "审核成本中心申请"])
  }
})

test("English Trace facts preserve business identities without freezing fixed result states", async () => {
  await inEnglish(traces.TraceFacts({
    title: "业务归因", localizeValues: false, facts: [["组织", names[0]], ["人员", names[1]]],
  }), names, ["业务归因"])
  await inEnglish(traces.TraceFacts({
    title: "调用结果", facts: [["one", "失败"], ["two", "成功"], ["three", "未知"], ["four", "网关记录未匹配"]],
  }), [], ["失败", "成功", "未知", "网关记录未匹配"])
})

test("English filters clear business selections without retaining ignored-node metadata", async () => {
  for (const showLabel of [true, false]) {
    const props = { label: "部门", icon: "svg", showLabel, localizeOptions: false,
      value: "one", options: [{ value: "one", label: names[0] }], onChange() {} }
    const selected = filters.FilterMenuField(props)
    const cleared = filters.FilterMenuField({ ...props, value: undefined })
    const elements = value => Array.isArray(value) ? value.flatMap(elements)
      : value && typeof value === "object" ? [value, ...elements(value.props?.render), ...elements(value.props?.children)] : []
    const selectedValue = elements(selected).find(node => node.type === "span" && node.props.title === names[0])
    const clearedValue = elements(cleared).find(node => node.type === "span"
      && node.props.children === (showLabel ? "全部" : "部门"))
    assert.ok(selectedValue && clearedValue)
    const body = await inEnglish(selected, [names[0]])
    if (selectedValue.key !== clearedValue.key || selectedValue.type !== clearedValue.type) {
      await inEnglish(cleared, [], [showLabel ? "全部" : "部门"])
      continue
    }
    const reused = body.querySelectorAll("span").find(node => node.getAttribute("title") === names[0])
    reused.attributes.delete("data-no-localize")
    reused.attributes.delete("title")
    reused.childNodes = [{ nodeType: 3, data: showLabel ? "全部" : "部门", parentElement: reused, childNodes: [],
      get textContent() { return this.data } }]
    await startPhraseConversion(body, () => false, "en", async () => ({ translate }))
    assert.equal(reused.textContent, translate(showLabel ? "全部" : "部门"))
  }
})

test("English graph accessible actions translate while referenced names and titles stay raw", async () => {
  for (const [component, prefix, name] of [
    ["GatewayNode", "查看网关", graphContext.projection.gateways[0].name],
    ["ConnectionNode", "查看连接", graphContext.projection.connections[0].name],
    ["ModelNode", "查看模型", graphContext.projection.connections[0].models[0].display_name],
  ]) {
    const body = await inEnglish(graph[component]({
      data: { gatewayId: "gateway", connectionId: "connection", modelId: "model", radius: 60, innerRadius: 40 },
    }), [name], [prefix])
    const elements = body.querySelectorAll("*")
    const button = elements.find(node => node.tag === "button")
    const labels = button.getAttribute("aria-labelledby")
    assert.ok(labels)
    assert.equal(labels.split(" ").map(id => elements.find(node => node.getAttribute("id") === id)?.textContent).join(" "),
      `${translate(prefix)} ${name}`)
  }
})

test("English directory selectors preserve business labels and titles while status options translate", async () => {
  const { jsx } = require("react/jsx-runtime")
  await inEnglish(directory.DirectorySelect({
    label: "所属部门", value: "one", onChange() {},
    items: [
      ...names.map((label, index) => ({ value: index ? "two" : "one", label,
        display: jsx("span", { "data-no-localize": true, title: label, children: label }) })),
      { value: "automatic", label: "自动选择" },
    ],
  }), names, ["自动选择"])
  await inEnglish(directory.DirectorySelect({
    label: "人员状态", value: "active", onChange() {},
    items: [{ value: "active", label: "已启用" }, { value: "archived", label: "已归档" }],
  }), [], ["已启用", "已归档"])
})

async function directoryFragments() {
  const source = readFileSync(new URL("../../../frontend/src/pages/organization-management-page.tsx", import.meta.url), "utf8")
  const { parse } = await import(require.resolve("rolldown/utils"))
  const { program } = await parse("organization-management-page.tsx", source)
  const found = []
  function visit(node) {
    if (!node || typeof node !== "object") return
    if (node.type === "JSXElement") {
      const attributes = node.openingElement.attributes
      const classes = attributes.find(attribute => attribute.name?.name === "className")?.value
      const value = classes ? source.slice(classes.start, classes.end) : ""
      if (value.includes("directory-audit-reason") || node.openingElement.name.name === "button"
        && /directory-(?:organization-row|tree-node directory-tree-department|tree-node directory-tree-team)/.test(value)) found.push(node)
    }
    for (const value of Object.values(node)) {
      if (Array.isArray(value)) value.forEach(visit)
      else if (value && typeof value === "object") visit(value)
    }
  }
  visit(program)
  assert.equal(found.length, 4)
  const entry = "\0actual-directory-localization.tsx"
  const bundle = await rolldown({
    input: entry, external: value => value === "react/jsx-runtime",
    transform: { jsx: { runtime: "automatic" } },
    plugins: [{ name: "actual-directory-renderers", resolveId: value => value === entry ? entry : null,
      load: value => value === entry ? found.map((node, index) => `
        export function Fragment${index}({event,org,unit,team}) {
          const effectiveOrgId="org",effectiveUnitId="unit",expanded=true;
          const cn=(...values)=>values.filter(Boolean).join(" ");
          const selectOrganization=()=>{},selectUnit=()=>{};
          const Building2="svg",Users="svg",UserRound="svg",ChevronRight="svg",Badge="span";
          const managedDirectoryStatus=value=>value,statusNames={archived:"已归档"};
          return ${source.slice(node.start, node.end)};
        }`).join("\n") : null }],
  })
  const exports = {}
  try { runInNewContext((await bundle.generate({ format: "cjs" })).output[0].code, { exports, require }) }
  finally { await bundle.close() }
  return Object.values(exports)
}

test("English directory audit reasons and tree titles stay raw while archived badges translate", async () => {
  const props = {
    org: { id: "org", name: names[0], status: "archived" },
    unit: { id: "unit", name: names[0], status: "archived" },
    team: { id: "team", name: names[0], status: "archived" },
    event: { reason: "发版验证：人员恢复后加入核心验收团队，发布模型应用（复核）", source: "manual" },
  }
  for (const [index, Fragment] of (await directoryFragments()).entries()) {
    await inEnglish(Fragment(props), [index < 3 ? names[0] : props.event.reason],
      index < 3 ? ["已归档"] : [])
  }
})
test("APIM published-model summary returns to translated fixed copy after the last model is removed", async () => {
  const tree = publishedModels => fragment("components/model-management/apim-gateway-workspace.tsx",
    (code, node) => node.openingElement.name.name === "div" && code.startsWith('<div className="model-pricing-cell"')
      && code.includes("publishedModels.length"), { publishedModels, entry: { target: { target: { api_id: "api" } } } },
    { publishedModelSummary: () => "1" })
  const before = await inEnglish(await tree([{ display_name: names[0] }]), [names[0]])
  await inEnglish(await tree([]), [], ["尚未发布模型"], before)
})

test("Application ownership names can be unassigned without freezing the English fallback", async () => {
  for (const field of ["organization", "department", "person"]) {
    const tree = value => fragment("pages/applications-page.tsx",
      (code, node) => node.openingElement.name.name === "dd"
        && code.includes(`application.${field}_name`), {
        application: { [`${field}_name`]: value, [`${field}_assignment_supported`]: true },
        canManage: false, governanceWriteAvailable: false,
      })
    const before = await inEnglish(await tree(names[0]), [names[0]])
    await inEnglish(await tree(null), [], ["未分配"], before)
  }
})

test("Anomaly scope names and choices remain raw while switching to the global scope translates", async () => {
  const tree = scope_type => fragment("data-sources/apim/pages/anomaly-rule-management.tsx",
    (code, node) => node.openingElement.name.name === "div" && code.startsWith("<div><strong>{scopeLabels[rule.scope_type]}")
      && code.includes("scopeName(rule"), { rule: { scope_type }, entities: {}, models: [] },
    { scopeLabels: { department: "部门", global: "全部范围" },
      scopeName: rule => rule.scope_type === "global" ? "全部范围" : names[0] })
  const before = await inEnglish(await tree("department"), [names[0]], ["部门"])
  await inEnglish(await tree("global"), [], ["全部范围"], before)
})

test("Anomaly business scope selectors protect option names and preserve missing-selection prompts", async () => {
  const options = names.map((label, index) => ({ value: String(index), label }))
  const tree = scopeId => fragment("data-sources/apim/pages/anomaly-rule-management.tsx",
    (code, node) => node.openingElement.name.name === "Select" && code.startsWith("<Select value={scopeId"),
    { options, scopeId, selectedScope: options.find(option => option.value === scopeId), setScopeId() {} })
  await inEnglish(await tree("0"), names)
  await inEnglish(await tree("missing"), names, ["选择对象"])
})

test("Invocation APIM selection keeps a translated prompt for a missing selected id", async () => {
  const tree = present => fragment("data-sources/apim/pages/dashboard-invocation.tsx",
    code => code.startsWith('<SelectTrigger aria-label="APIM 实例"'), {
      explicitGateway: true, registry: { data: { gateways: present ? [{ id: "target", name: names[0] }] : [] } },
      gatewaySelection: { targetId: "target" }, invocationGateway: present ? { name: names[0] } : undefined,
    })
  await inEnglish(await tree(true), [names[0]])
  await inEnglish(await tree(false), [], ["选择 APIM 实例"])
})

test("Copilot cost-center selection falls back when the selected business object disappears", async () => {
  const tree = present => fragment("data-sources/github-copilot/pages/governance-page.tsx",
    code => code.startsWith('<SelectTrigger aria-label="目标成本中心"'), {
      selected: "center", activeOptions: present ? [{ id: "center", name: names[0] }] : [],
      selectedCenter: present ? { name: names[0] } : undefined,
    })
  await inEnglish(await tree(true), [names[0]])
  await inEnglish(await tree(false), [], ["选择成本中心"])
})

test("Budget department selectors preserve raw values and missing-object fallback", async () => {
  const source = readFileSync(new URL("../../../frontend/src/data-sources/apim/pages/budget-page.tsx", import.meta.url), "utf8")
  if (source.includes("people-team-trigger")) {
    const tree = teamId => fragment("data-sources/apim/pages/budget-page.tsx",
      code => code.startsWith('<SelectTrigger aria-label="人员预算团队"'), {
        teamId, teams: [{ id: "team", name: names[0] }], selectedTeam: teamId ? { name: names[0] } : undefined,
      })
    await inEnglish(await tree("team"), [names[0]])
    await inEnglish(await tree(""), [], ["全部团队"])
    return
  }
  const tree = present => fragment("data-sources/apim/pages/budget-page.tsx",
    code => code.startsWith('<SelectTrigger aria-label="人员预算部门"'), {
      departmentId: "department", departments: present ? [{ scope_id: "department", scope_name: names[0] }] : [],
      selectedDepartment: present ? { scope_name: names[0] } : undefined,
    })
  await inEnglish(await tree(true), [names[0]])
  await inEnglish(await tree(false), [], ["选择部门"])
})

test("Budget model-access history retains its raw transition tooltip", async () => {
  const event = { id: "models", event_type: "model_access", user_name: names[0], previous_model_ids: ["a"],
    new_model_ids: ["b"], changed_by: "owner", changed_at: "2026-12-14T00:00:00Z" }
  const body = await inEnglish(budgets.BudgetHistory({ data: { history: [event] },
    models: [{ id: "a", display_name: names[0] }, { id: "b", display_name: names[1] }] }), names)
  assert.equal(body.querySelectorAll("p")[0].getAttribute("title"), `${names[0]} → ${names[1]}`)
})

test("Router personnel department selection and select-entire-department accessible name stay raw", async () => {
  const tree = selectedDeptId => fragment("pages/model-router-page.tsx",
    (code, node) => node.openingElement.name.name === "Select" && code.startsWith("<Select value={selectedDeptId}"),
    { selectedDeptId, departments: [{ id: "one", name: names[0] }], selectedDepartment: { id: "one", name: names[0] }, setSelectedDeptId() {} })
  await inEnglish(await tree("one"), [names[0]], ["全部部门"])
  await inEnglish(await tree("all"), [names[0]], ["全部部门"])
  const header = await fragment("pages/model-router-page.tsx",
    code => code.startsWith('<div className="router-access-dept-header"'), {
      group: { id: "one", name: names[0] }, router: { id: "router" }, labelId: "router-label", allDeptAssigned: false,
      someDeptAssigned: false, busy: false, collapsed: false, deptAssignedCount: 0, deptTotal: 1,
      toggleEntireDept() {}, toggleDeptCollapse() {},
    }, { getIntlLocale: () => "en-US" })
  assertAccessible(await inEnglish(header, [names[0]]), names[0], "选择整个部门")
})

test("Business chart tooltips preserve categories and series while metric labels still translate", async () => {
  await inEnglish(tooltips.FinOpsChartTooltip({
    active: true, label: names[0], payload: [{ name: names[1], value: 1 }],
    localizeLabel: false, localizeNames: false,
  }), names)
  await inEnglish(tooltips.FinOpsChartTooltip({
    active: true, label: "部门", payload: [{ name: "已使用", value: 1 }],
  }), [], ["部门", "已使用"])
})

test("Business chart legends keep category labels raw and fixed series labels localizable", async () => {
  await inEnglish(legends.ChartSeriesLegend({
    className: "legend", items: names.map(label => ({ key: label, label })), hiddenSeries: [],
    onToggle() {}, localizeLabels: false,
  }), names)
  await inEnglish(legends.ChartSeriesLegend({
    className: "legend", items: [{ key: "usage", label: "已使用" }], hiddenSeries: [], onToggle() {},
  }), [], ["已使用"])
})

test("Budget progress, enforcement and row actions expose raw scope names with English actions", async () => {
  const item = { scope_type: "department", scope_id: "department", scope_name: names[0], used_tokens: 1,
    status: "healthy", token_limit: 10, remaining_tokens: 9, forecast_tokens: 1,
    usage_percent: 10, warning_threshold_percent: 80 }
  const tree = budgets.BudgetRow({ item, canManage: true, depth: 0, hasChildren: false,
    parentAllocated: true, enforcement: { mode: "block" }, onToggle() {}, onEdit() {} })
  const body = await inEnglish(tree, [names[0]])
  for (const action of ["已使用", "改为仅告警", "操作"]) assertAccessible(body, names[0], action)
})

test("Dashboard business KPI values and governance signal accessible labels remain raw", async () => {
  await inEnglish(traces.Kpi({ label: "部门", value: names[0], change: null, icon: "svg",
    localizeValue: false }), [names[0]], ["部门"])
  const signal = { id: "signal", title: "调用异常", description: "", severity: "warning",
    dimension_name: names[0], actual_value: 1, threshold_value: 2, detected_at: "2026-12-14T00:00:00Z" }
  const tree = await fragment("data-sources/apim/pages/dashboard-page.tsx",
    (code, node) => node.openingElement.name.name === "button" && code.startsWith('<button type="button" className="governance-signal-row"'),
    { item: signal, onSelect() {}, labelId: "signal-label", timezone: "UTC" },
    { getIntlLocale: () => "en-US", formatUsageTimestamp: () => "time" })
  assertAccessible(await inEnglish(tree, [names[0]]), names[0], "查看信号详情")
})

test("Created applications retain their entered name in the confirmation description", async () => {
  const tree = accepted => fragment("components/applications/application-create-dialog.tsx",
    (code, node) => node.openingElement.name.name === "DialogDescription" && code.includes("accepted"),
    { accepted, displayName: names[0] })
  await inEnglish(await tree(true), [names[0]])
  await inEnglish(await tree(false), [], ["独立的 APIM 订阅、调用密钥和预算。"])
})

test("Assistant and report chart category ticks, KPI labels and table cells preserve business data", async () => {
  const chart = { category_key: "category", category_label: "部门", rows: [{ category: names[0], value: 1 }],
    series: [{ key: "value", label: "已使用" }], unit: "tokens" }
  await inEnglish(charts.CategoryAxisTick({ x: 1000, payload: { value: names[0] } }), [names[0]])
  await inEnglish(charts.ChartBody({ chart: { ...chart, kind: "kpi" } }), [names[0]])
  await inEnglish(charts.ChartBody({ chart: { ...chart, kind: "table" } }), [names[0]], ["部门", "已使用"])
})

test("Runtime serving-application rows preserve the business application name", async () => {
  await inEnglish(await fragment("pages/model-management-page.tsx",
    code => code.startsWith('<div className="serving-agent-row"'),
    { agent: { id: "application", name: names[0], calls: 1 } }), [names[0]])
})

test("Budget personnel selection uses an English action plus the raw person name", async () => {
  const item = { scope_id: "person", scope_name: names[0], allowed_model_ids: [], model_policy_configured: false,
    token_limit: 10, used_tokens: 1, remaining_tokens: 9, usage_percent: 10, warning_threshold_percent: 80 }
  const tree = await fragment("data-sources/apim/pages/budget-page.tsx",
    code => code.startsWith('<div className="people-table-row"'), {
      item, canManage: true, selectedIds: new Set(), allMatching: false, models: [], labelId: "people",
      togglePerson() {}, setSelectedIds() {}, setAllMatching() {}, setBulkOpen() {}, bulk: {}, removePerson: {},
    }, { BudgetProgress: "span", budgetLimit: () => 10, budgetStatusLabel: () => "正常",
      formatFullTokens: String })
  assertAccessible(await inEnglish(tree, [names[0]], ["正常"]), names[0], "选择")
})

test("Directory scope badges preserve their business-name tooltip while permission labels translate", async () => {
  await inEnglish(organization.MenuGroupTags({ groups: ["department_admin"],
    scopes: [{ scope_kind: "department", scope_name: names[0] }] }), [names[0]], ["部门管理员"])
})

test("Directory connection badge tooltips stay raw without freezing the sync status", async () => {
  const tree = enabled => fragment("pages/organization-management-page.tsx",
    (code, node) => code.includes('className="directory-source-badge"') && code.includes("item.name")
      && (node.openingElement.name.name === "Badge" || node.openingElement.name.object?.name === "Tooltip"
        && node.openingElement.name.property?.name === "Provider"), {
      item: { id: "connection", name: names[0], enabled, validated_revision: 1, revision: 1, last_success_at: null },
    }, { Tooltip: tooltipParts })
  const before = await inEnglish(await tree(false), [names[0]], ["未启用"])
  await inEnglish(await tree(true), [names[0]], ["尚未同步"], before)
})

test("Directory personnel actions reference the existing raw name and a translated action label", async () => {
  const values = { person: { id: "person", display_name: names[0], governance_user_id: "person",
    employee_number: null }, labelId: "directory", owner: true, capabilities: { can_invite_people: false },
    setEditor() {}, setAction() {}, setInvitationPeople() {} }
  const identity = await fragment("pages/organization-management-page.tsx",
    (code, node) => node.openingElement.name.name === "td" && code.includes("person.display_name")
      && code.includes("person.governance_user_id"), values)
  const action = await fragment("pages/organization-management-page.tsx",
    (code, node) => node.openingElement.name.name === "td" && code.includes("directory-person-trigger"),
    values, { canInvitePerson: () => false })
  assertAccessible(await inEnglish([identity, action], [names[0]]), names[0], "操作")
})

test("Invitation checkboxes use the raw displayed person name as their accessible label", async () => {
  const person = { id: "person", display_name: names[0], app_user_id: null, status: "active",
    manual_disabled: false, source_disabled: false, externally_managed: false, department_id: "dept",
    contact_email: "person@example.test", governance_user_id: "person" }
  const body = await inEnglish(invitations.UserInvitationDialog({ people: [person], onClose() {}, onSent() {} }),
    [names[0]], ["发送注册邀请"])
  const nodes = body.querySelectorAll("*")
  const checkbox = nodes.find(node => node.tag === "Checkbox")
  const labelledBy = checkbox.getAttribute("aria-labelledby")
  assert.ok(labelledBy)
  assert.equal(nodes.find(node => node.getAttribute("id") === labelledBy)?.textContent, names[0])
})

test("Native client subscription and gateway select titles preserve raw business names", async () => {
  const selected = { subscription_id: "subscription", application_name: names[0], subscription_name: names[1],
    gateway_id: "gateway", gateway_name: names[0] }
  const tree = await fragment("pages/client-downloads-page.tsx",
    code => code.startsWith('<div className="client-downloads-fields"'), {
      selected, items: [selected], busy: false, keyKind: "primary",
      setSubscription() {}, setAcknowledged() {}, setNotice() {}, setError() {}, setKeyKind() {},
    })
  await inEnglish(tree, names, ["应用订阅", "平台网关", "主密钥"])
})
