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
let messageTemplate
const messages = await load("components/business-name-text.tsx", [], {
  react: { ...require("react"), ...hooks, useState: () => [{
    source: messageTemplate, locale: "en", text: translate(messageTemplate),
  }, () => {}] },
})
function BusinessNameText(props) {
  messageTemplate = props.children
  return messages.BusinessNameText(props)
}
const shared = await load("data-sources/apim/pages/dashboard-shared.tsx")
const filters = await load("components/finops/filter-menu-field.tsx")
const applications = await load("pages/applications-page.tsx", [
  "ApplicationBudgetDialog", "ApplicationOrganizationDialog", "ApplicationModelAccessDialog",
])
const budgets = await load("data-sources/apim/pages/budget-page.tsx", ["BudgetHistory", "BudgetRiskPanel", "BudgetRow", "BudgetProgress", "BudgetKpis"])
const copilotBudgets = await load("data-sources/github-copilot/pages/budget-page.tsx", ["ReviewDialog", "CostCenterReviewDialog"])
const traces = await load("data-sources/apim/pages/dashboard-page.tsx", ["TraceFacts", "Kpi"])
const tooltips = await load("components/finops/chart-tooltip.tsx")
const legends = await load("components/finops/chart-legend.tsx")
const charts = await load("components/charts/chart-card.tsx", ["ChartBody", "CategoryAxisTick"])
const healthLogic = await load("lib/runtime-health.ts")
const healthCopy = await load("components/model-management/runtime-health-description.tsx", [], {
  "../../lib/runtime-health": healthLogic, "@base-ui/react/tooltip": { Tooltip: primitives },
})
const vendorLabels = await load("components/model-management/model-vendor-select.tsx")
const providerLabels = await load("pages/model-management-page.tsx",
  ["providerInventoryName", "providerInventoryVendor"], {
    "../components/brand-logos": { providerBrandFromIdentity: () => "generic", ProviderBrandLogo: "svg",
      gatewayBrandFromIdentity: () => "apim", GatewayBrandLogo: "svg" },
    "../components/model-management/model-vendor-select": vendorLabels,
  })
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
    assert.ok(originals.length, `Business value was not rendered: ${name}`)
    for (const [node, original] of originals) assert.ok(node.data.includes(name), `${original} became ${node.data}`)
    for (const [element, key, original] of attributes.filter(([, , value]) => value.includes(name))) {
      assert.ok(element.getAttribute(key).includes(name), `${key}: ${original} became ${element.getAttribute(key)}`)
    }
  }
  for (const label of fixed) {
    assert.notEqual(translate(label), label)
    assert.ok(body.textContent.includes(translate(label)), `Fixed copy did not translate: ${label}`)
    for (const [node, original] of texts.filter(([, value]) => value.includes(label)
      && !names.some(name => value.includes(name)))) {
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
      exports, require, ...imports, BusinessNameText, BUSINESS_NAME_TOKEN: messages.BUSINESS_NAME_TOKEN,
      ...healthCopy, ...providerLabels, ...globals,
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
    const body = await inEnglish(selected, [names[0]])
    await inEnglish(cleared, [], [showLabel ? "全部" : "部门"], body)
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

test("Assistant charts preserve business categories while KPI metric names remain localizable", async () => {
  const chart = { category_key: "category", category_label: "部门", rows: [{ category: names[0], value: 1 }],
    series: [{ key: "value", label: "已使用" }], unit: "tokens" }
  await inEnglish(charts.CategoryAxisTick({ x: 1000, payload: { value: names[0] } }), [names[0]])
  await inEnglish(charts.ChartBody({ chart: { ...chart, kind: "kpi", rows: [{ category: "请求数", value: 1 }] } }),
    [], ["请求数"])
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

const expandedName = "模型发布人员应用团队组织预算（复核）"

test("Router action menus and mobile drawer descriptions preserve the router name", async () => {
  const row = await fragment("pages/model-router-page.tsx",
    code => code.startsWith('<div className={`router-list-row'), {
      router: { id: "router", name: expandedName, status: "draft", updated_at: "2026-12-14", version: 0 },
      selectedId: "", labelId: "router-list", busy: false, dirty: false, canManage: false, readOnly: false,
      onSelect() {}, onRename() {}, onDuplicate() {}, onAccess() {}, onDisable() {}, onDelete() {},
    }, { STATUS_LABELS: { draft: "草稿" }, relativeUpdatedAt: () => "" })
  assertAccessible(await inEnglish(row, [expandedName], ["草稿"]), expandedName, "操作")
  await inEnglish(await fragment("pages/model-router-page.tsx",
    code => code.startsWith('<DialogDescription className="sr-only">') && code.includes("selectedRouter"),
    { selectedRouter: { name: expandedName } }), [expandedName])
})

test("Router canvas drawer and configuration branches preserve entered node labels", async () => {
  await inEnglish(await fragment("components/model-router/router-canvas.tsx",
    code => code.startsWith('<DialogDescription className="sr-only">') && code.includes("selectedNodeId"), {
      definition: { nodes: [{ id: "node", label: expandedName }] }, selectedNodeId: "node", routerName: "router",
    }), [expandedName])
  await inEnglish(await fragment("components/model-router/router-config-form.tsx",
    code => code.startsWith('<div className="router-condition-heading"'),
    { node: { label: expandedName }, routes: [] }), [expandedName], ["未连接分支"])
  await inEnglish(await fragment("components/model-router/router-config-form.tsx",
    code => code.startsWith('<div className="router-branch-context"'), {
      activeBranch: { candidate: { label: expandedName }, condition: { label: expandedName }, routeLabel: expandedName },
    }), [expandedName])
})

test("Rule switch and edit controls use a raw rule identity and English action labels", async () => {
  const row = await fragment("data-sources/apim/pages/anomaly-rule-management.tsx",
    code => code.startsWith('<div className="anomaly-rule-row"'), {
      rule: { id: "rule", name: expandedName, enabled: true, scope_type: "global", severity: "warning" },
      labelId: "rule", busy: false, canManage: true, entities: {}, models: [], save: {}, remove: {}, setEditing() {},
    }, { metricLabels: {}, sampleLabel: () => "", conditionLabel: () => "", scopeLabels: { global: "全部范围" },
      scopeName: () => "全部范围" })
  const body = await inEnglish(row, [expandedName], ["全部范围"])
  assertAccessible(body, expandedName, "停用")
  assertAccessible(body, expandedName, "编辑")
})

test("Governance rule titles stay raw in signal rows, descriptions, and missing-rule fallbacks", async () => {
  const item = { id: "rule", title: expandedName, description: "", severity: "warning",
    dimension_name: "scope", actual_value: 1, threshold_value: 2, detected_at: "2026-12-14" }
  await inEnglish(await fragment("data-sources/apim/pages/dashboard-page.tsx",
    code => code.startsWith('<button type="button" className="governance-signal-row"'),
    { item, onSelect() {}, labelId: "signal", timezone: "UTC" },
    { getIntlLocale: () => "en-US", formatUsageTimestamp: () => "" }), [expandedName])
  await inEnglish(await fragment("data-sources/apim/pages/dashboard-page.tsx",
    (code, node) => node.openingElement.name.name === "DialogDescription" && code.includes("signal.title"),
    { signal: { title: expandedName } }), [expandedName])
  await inEnglish(await fragment("data-sources/apim/pages/dashboard-page.tsx",
    code => code.startsWith("<div><dt>触发规则</dt>"),
    { signal: { title: expandedName }, rule: undefined }), [expandedName], ["触发规则"])
})

test("Model connection names and gateway diagnostic controls preserve raw titles and accessible names", async () => {
  await inEnglish(await fragment("pages/model-management-page.tsx",
    code => code.startsWith('<div className="model-runtime-cell model-runtime-identity"'), {
      model: { runtime_name: expandedName, provider_name: expandedName }, runtime: undefined, runtimeVendor: null,
    }), [expandedName])
  const row = await fragment("pages/model-management-page.tsx",
    code => code.startsWith('<article className="model-list-row connection-list-row connection-gateway-child-row"'), {
      runtime: { id: "runtime" }, gateway: { id: "gateway", name: expandedName, nativeId: "edge", kind: "self_hosted" },
      apimName: "apim", labelId: "diagnostic", state: "unchecked", diagnosticMatches: false,
      disabled: false, checking: false, modelCount: 1, canManage: true, onCheck() {},
    }, { RuntimeHealth: "span" })
  assertAccessible(await inEnglish(row, [expandedName]), expandedName, "诊断")
})

test("Gateway console options and selected model and runtime names stay raw while default labels translate", async () => {
  for (const [label, values] of [
    ["运行时", { runtimeId: "runtime", selectedRuntime: { name: expandedName, is_default: true },
      registry: { runtimes: [{ id: "runtime", name: expandedName, is_default: true, enabled: true }] }, updateRuntime() {} }],
    ["模型", { selectedModel: { id: "model", display_name: expandedName },
      availableModels: [{ id: "model", display_name: expandedName }], setModelId() {} }],
  ]) {
    await inEnglish(await fragment("pages/model-management-page.tsx",
      code => code.startsWith('<div className="gateway-select-field"') && code.startsWith(`<div className="gateway-select-field"><span>${label}</span>`),
      values), [expandedName], [label])
  }
})

test("Connection dialog gateway names are protected in selected and option labels", async () => {
  await inEnglish(await fragment("components/model-management/connection-dialog.tsx",
    code => code.startsWith("<Select value={gatewayId}"), {
      gatewayId: "gateway", gateway: { id: "gateway", name: expandedName, implementation: "apim" },
      gateways: [{ id: "gateway", name: expandedName, implementation: "apim" }],
      busy: false, editing: false, setGatewayId() {}, setFormError() {},
    }, { gatewayBrandFromIdentity: () => "apim" }), [expandedName])
})

test("Infrastructure rows and target selectors preserve APIM and gateway identities", async () => {
  const entry = { deployment: { id: "gateway", display_name: expandedName, native_gateway_id: "edge",
    hosting_mode: "other", kind: "self_hosted", endpoint_url: "https://gateway", location: "region" },
    target: { target: { service_name: expandedName, service_location: "region", api_id: "api" } } }
  await inEnglish(await fragment("components/model-management/apim-gateway-workspace.tsx",
    code => code.startsWith('<article className="model-list-row connection-list-row infrastructure-resource-row gateway apim-gateway-child-row"'), {
      entry, labelId: "infrastructure", managed: false, connected: false, publishedModels: [], location: "region",
      busy: false, lifecycleAvailable: false, validating: false,
      onValidate() {}, onEdit() {}, onChange() {}, onRemove() {},
    }, { GatewayDeploymentMetadata: "span", GatewayReadiness: "span", InfrastructureActions: "span",
      publishedModelSummary: () => "", ApimLogo: "svg" }), [expandedName], ["尚未发布模型"])
  const targets = await load("components/model-management/apim-gateway-workspace.tsx", ["TargetSelect"])
  await inEnglish(targets.TargetSelect({ targets: [{ target: { gateway_profile_id: "target", service_name: expandedName } }],
    value: "target", onChange() {} }), [expandedName], ["APIM 实例"])
})

test("Runtime diagnostics and application quickstarts display raw model and gateway selections", async () => {
  await inEnglish(await fragment("components/model-management/runtime-diagnostic-dialog.tsx",
    code => code.startsWith("<SelectTrigger aria-labelledby={targetLabelId}"), {
      targetLabelId: "target", option: { model_name: expandedName, gateway_name: expandedName },
    }), [expandedName])
  await inEnglish(await fragment("components/finops/application-client-quickstart.tsx",
    code => code.startsWith('<label><span>模型</span>'), {
      selectedModel: { id: "model", display_name: expandedName, model_key: "model-key" },
      modelOptions: [{ value: "model", label: `${expandedName} · model-key` }], setSelectedModelId() {},
    }), [expandedName], ["模型"])
})

test("Budget model choices expose the raw model name and a translated selection action", async () => {
  const tree = await fragment("data-sources/apim/pages/budget-page.tsx",
    code => code.startsWith('<div className="people-model-option"'), {
      model: { id: "model", display_name: expandedName, provider_name: "provider", model_key: "key" },
      labelId: "budget-model", selectedIds: new Set(), toggleModel() {},
    })
  assertAccessible(await inEnglish(tree, [expandedName]), expandedName, "选择模型")
})

test("Release group accessible identities preserve raw gateway names", async () => {
  await inEnglish(await fragment("pages/gateway-releases-page.tsx",
    code => code.startsWith('<section className="gateway-release-group"'), {
      group: { gatewayId: "gateway", gatewayName: expandedName, releases: [] }, labelId: "release",
      contentId: "group-content", closeOnSelect: false, collapsed: true, toggleGatewayGroup() {},
    }), [expandedName])
})

test("Copilot team descriptions and chart categories preserve user-entered names", async () => {
  await inEnglish(await fragment("data-sources/github-copilot/pages/governance-page.tsx",
    (code, node) => node.openingElement.name.name === "p" && code.includes("team.description"),
    { team: { description: expandedName } }), [expandedName])
  const copilot = await load("data-sources/github-copilot/pages/dashboard-page.tsx", ["ChartTooltip"])
  await inEnglish(copilot.ChartTooltip({ active: true, label: expandedName,
    payload: [{ name: "已使用", value: 1 }] }), [expandedName], ["已使用"])
})

test("Connection filter titles keep business names while multi-selection counts remain English", async () => {
  const tree = await fragment("components/model-management/model-inventory-filter-menu.tsx",
    code => code.startsWith('<DropdownMenuSubTrigger className="model-filter-option"'), {
      option: { value: "apim", label: expandedName }, filters: { apim: [] },
    })
  await inEnglish(tree, [expandedName])
})

test("Destructive model, connection, gateway and router messages translate fixed templates before inserting names", async () => {
  for (const [path, identity, values] of [
    ["pages/model-management-page.tsx", "model.display_name", { model: { display_name: expandedName } }],
    ["pages/model-management-page.tsx", "runtime.name", { runtime: { name: expandedName } }],
    ["pages/model-management-page.tsx", "gateway.name", { gateway: { name: expandedName } }],
    ["pages/model-router-page.tsx", "deleteTarget.name", { deleteTarget: { name: expandedName } }],
    ["pages/model-router-page.tsx", "disableTarget.name", { disableTarget: { name: expandedName } }],
  ]) {
    const body = await inEnglish(await fragment(path,
      (code, node) => node.openingElement.name.name === "AlertDialogDescription" && code.includes(identity),
      values), [expandedName])
    assert.doesNotMatch(body.textContent.replaceAll(expandedName, ""), /[\u4e00-\u9fff]/)
    assert.match(body.textContent, /Delete|Disable/)
  }
})

test("Business-name messages translate only the fixed template through the locale API", async () => {
  let state = null
  const effects = [], requests = []
  const actual = await load("components/business-name-text.tsx", [], {
    react: { ...require("react"), useState: () => [state, value => { state = value }],
      useEffect: effect => effects.push(effect) },
    "../locales/index": { useLocale: () => ({ locale: "en" }), translateForLocale: async value => {
      requests.push(value)
      return translate(value)
    } },
  })
  const template = `将从 Turnstile 删除“${actual.BUSINESS_NAME_TOKEN}”。历史用量和上游模型会保留。`
  actual.BusinessNameText({ name: expandedName, children: template })
  effects[0]()
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(requests, [template])
  const body = await inEnglish(actual.BusinessNameText({ name: expandedName, children: template }), [expandedName])
  assert.doesNotMatch(body.textContent.replaceAll(expandedName, ""), /[\u4e00-\u9fff]/)
})

test("Strategy weight inputs bind the raw model identity to a translated weight label", async () => {
  const tree = await fragment("components/model-router/strategy-model-editor.tsx",
    code => code.startsWith('<div className="router-strategy-model-row"'), {
      config: { model_id: "model", weight: 20 }, model: { display_name: expandedName, provider_name: "provider", status: "available" },
      labelId: "strategy", index: 0, orderedMode: false, weightedMode: true, modelBasedMode: false,
      constraintsExpanded: false, configs: [{}], updateConfig() {}, moveConfig() {}, setExpandedModelId() {},
    }, { routerModelStatusLabel: () => "可用" })
  assertAccessible(await inEnglish(tree, [expandedName], ["权重"]), expandedName, "权重")
})

test("Deployment pool weights and accessible list labels preserve runtime and deployment names", async () => {
  const tree = await fragment("components/model-management/deployment-resilience-editor.tsx",
    code => code.startsWith('<div className="router-resilience-runtime"'), {
      deployment: { model_id: "model", deployment_name: expandedName, runtime_name: expandedName },
      labelId: "pool", model: { display_name: expandedName }, shownSelected: true, primary: false,
      canManage: true, busy: false, selected: true, candidates: { isPending: false }, verifiedIds: new Set(["model"]),
      draft: { members: [] }, hasEffectivePool: true, hasPendingPool: false, member: { priority: 0, weight: 20 },
      mode: "weighted", trafficShare: 20, connectionBrand: "generic", connectionName: expandedName,
      membershipState: "已生效", role: "成员", unavailable: false, toggleDeployment() {}, changeWeight() {},
    })
  assertAccessible(await inEnglish(tree, [expandedName], ["权重"]), expandedName, "权重")
})

test("Provisioning rows preserve gateway names in accessible group labels without freezing task placeholders", async () => {
  const tree = await fragment("components/model-management/self-hosted-gateway-dialog.tsx",
    code => code.startsWith('<section className="connection-provider-group gateway-provision-item"'), {
      details: { name: expandedName, nativeId: "edge" }, operation: { id: "operation", status: "running" },
      target: { target: { service_name: "service", api_id: "api" } }, busy: false, canManage: false,
      runtime: null, blocked: false, failed: false, onRetry() {},
      status: "正在创建网关", steps: [], retry: {},
    }, { GatewayProvisionStatus: "span", GatewayProvisionActions: "span" })
  await inEnglish(tree, [expandedName])
})

test("Connection detail facts isolate the raw connection identity from unavailable fixed copy", async () => {
  const tree = selectedConnection => fragment("components/model-management/model-inventory-graph.tsx",
    code => code.startsWith("<div><dt>Connection</dt>"), {
      selectedConnection,
    })
  const before = await inEnglish(await tree({ runtime: {}, name: expandedName }), [expandedName])
  await inEnglish(await tree({ runtime: null, name: "连接未记录" }), [], ["连接未记录"], before)
})

test("Generic filter options keep fixed labels localizable when business labels are replaced", async () => {
  const props = { label: "部门", icon: "svg", value: "one", onChange() {}, showLabel: true }
  const before = await inEnglish(filters.FilterMenuField({ ...props, localizeOptions: false,
    options: [{ value: "one", label: expandedName }] }), [expandedName])
  await inEnglish(filters.FilterMenuField({ ...props, localizeOptions: true,
    options: [{ value: "one", label: "已启用" }] }), [], ["已启用"], before)
})

test("Application APIM category cards separate gateway names from the fixed All category", async () => {
  const tree = card => fragment("pages/applications-page.tsx",
    code => code.startsWith('<span className="subscriptions-category-copy"'), {
      card, applications: { isLoading: false },
    })
  const before = await inEnglish(await tree({ id: "gateway", name: expandedName, items: [] }), [expandedName])
  await inEnglish(await tree({ id: null, name: "全部", items: [] }), [], ["全部"], before)
})

test("APIM instance group identities reference their original service names", async () => {
  const tree = await fragment("components/model-management/apim-gateway-workspace.tsx",
    code => code.startsWith('<section className="connection-provider-group apim-target-group"'), {
      labelId: "apim-table", targetId: "target", displayName: expandedName, resourceLabel: expandedName,
      item: { target: { service_name: expandedName, capabilities: {} } }, profiles: [], entries: [],
      expanded: false, childrenId: "children", busy: false, inventorySyncAvailable: false,
      lifecycleAvailable: false, gatewayAttachmentAvailable: false, syncingId: null,
    }, { publishedModelSummary: () => "尚未发布模型", connectionLabel: () => "未连接",
      ResourceReadiness: "span", InfrastructureActions: "span" })
  const body = await inEnglish(tree, [expandedName], ["尚未发布模型"])
  assertAccessible(body, expandedName, "")
})

test("Self-hosted model tooltips isolate names from fixed summary and menu actions", async () => {
  const entry = { target: { target: { service_name: expandedName, resource_group: "rg", api_id: "api" } },
    published_models_available: false }
  await inEnglish(await fragment("components/model-management/apim-gateway-workspace.tsx",
    code => code.startsWith('<div className="model-runtime-cell" role="cell">')
      && code.includes("published_models_available"), {
      entry, publishedModels: [{ display_name: expandedName }],
    }), [expandedName], ["模型关系需升级 API"])
  const actions = await load("components/model-management/apim-gateway-workspace.tsx", ["InfrastructureActions"], {
    "../../providers/auth-provider": { useAuth: () => ({ user: { role: "owner" } }) },
  })
  const body = await inEnglish(actions.InfrastructureActions({ name: expandedName, checkLabel: "验证连接",
    removeLabel: "删除", busy: false, checking: false, checkDisabled: false, removeDisabled: false,
    onCheck() {}, onRemove() {},
  }), [expandedName], ["验证连接", "更多操作"])
  assertAccessible(body, expandedName, "更多操作")
})

test("Budget delegation and joint-ledger gateway selectors preserve raw selected names and prompts", async () => {
  const values = { readinessGateway: "gateway", readinessOptions: [{ value: "gateway", label: expandedName }],
    selectedReadinessGateway: { value: "gateway", label: expandedName },
    readinessMutation: { isPending: false }, setReadinessGateway() {} }
  const picker = await inEnglish(await fragment("pages/gateway-releases-page.tsx",
    code => code.startsWith('<label className="registry-field gateway-budget-target"'), values), [expandedName])
  assert.ok(picker.querySelectorAll("*").find(node => node.tag === "SelectValue").textContent.includes(expandedName))
  await inEnglish(await fragment("pages/gateway-releases-page.tsx",
    code => code.startsWith('<span className="gateway-budget-gateway"'), values), [expandedName])
  const empty = await inEnglish(await fragment("pages/gateway-releases-page.tsx",
    code => code.startsWith('<label className="registry-field gateway-budget-target"'),
    { ...values, readinessGateway: "missing", selectedReadinessGateway: undefined }), [])
  assert.equal(empty.querySelectorAll("*").find(node => node.tag === "SelectValue")
    .getAttribute("placeholder"), translate("选择 Gateway"))
})

test("Published gateway cells leave kind labels English and APIM service tooltips original", async () => {
  for (const kind of ["self_hosted", "managed"]) {
    await inEnglish(await fragment("pages/model-management-page.tsx",
      code => code.startsWith('<div className="model-target-cell" role="cell"') && code.includes("target.gateways.length"), {
        target: { apimName: expandedName, serviceName: expandedName,
          gateways: [{ id: "gateway", kind, nativeId: "edge", name: expandedName }] },
        emptyLabel: "目标未记录", unrecordedModelCount: 0,
      }), [expandedName], [kind === "managed" ? "托管网关" : "自托管"])
  }
})

test("Router canvas system edge labels remain localizable", async () => {
  const edges = await load("components/model-router/router-edge.tsx", [], {
    "@xyflow/react": { BaseEdge: "svg", EdgeLabelRenderer: "span", getBezierPath: () => ["", 0, 0] },
  })
  for (const label of ["正常输出", "异常策略"]) {
    await inEnglish(edges.RouterEdge({ id: "edge", label }), [], [label])
  }
})

test("Trace Gantt model names stay raw while stage and rule summaries translate after state changes", async () => {
  const span = { id: "attempt", stageLabel: "目标模型推理", detailLabel: "HTTP 200", modelLabel: expandedName,
    tone: "selected", startMs: 0, durationMs: 1, sharePct: 100, leftPct: 0, widthPct: 100 }
  const tree = value => fragment("data-sources/apim/pages/dashboard-page.tsx",
    code => code.startsWith('<div className="trace-router-gantt-label"'), { span: value })
  const before = await inEnglish(await tree(span), [expandedName], ["目标模型推理"])
  await inEnglish(await tree({ ...span, tone: "rule", modelLabel: "复用首轮模型" }), [], ["复用首轮模型"], before)
  const bar = await inEnglish(await fragment("data-sources/apim/pages/dashboard-page.tsx",
    code => code.startsWith('<div\n                className="trace-router-gantt-bar"'),
    { span }, { formatLatency: value => `${value} ms` }), [])
  const title = bar.querySelectorAll("*").find(node => node.getAttribute("className") === "trace-router-gantt-bar")
    .getAttribute("title")
  assert.ok(!title.includes(translate(expandedName)), `Raw name leaked into fixed timing title: ${title}`)
})

test("Trace conditions and probability names separate router and model data from fixed status copy", async () => {
  const tree = nodeLabel => fragment("data-sources/apim/pages/dashboard-page.tsx",
    code => code.startsWith('<div className="trace-condition-eval-main"'), {
      nodeLabel, fieldName: "模型", evaluation: { field: "model", operator: "equals" }, comparisonValue: null,
    }, { conditionOperatorLabels: { equals: "等于" } })
  const before = await inEnglish(await tree(expandedName), [expandedName], ["模型"])
  const empty = await inEnglish(await tree(undefined), [], ["模型"], before)
  assert.ok(empty.textContent.includes("Condition"))
  await inEnglish(await fragment("data-sources/apim/pages/dashboard-page.tsx",
    code => code.startsWith('<span className="trace-decision-prob-name"'),
    { candidateName: expandedName, isWinner: true }), [expandedName], ["选中"])
})

test("APIM onboarding groups resolve their original names through protected labels", async () => {
  const tree = await fragment("components/model-management/apim-onboarding-dialog.tsx",
    code => code.startsWith('<section className="connection-provider-group apim-target-group apim-onboarding-row"'), {
      name: expandedName, detailsId: "onboard", resourceLabel: expandedName,
      details: { endpoint: "https://gateway", apiId: "api" }, operation: { status: "succeeded", worker_available: true },
      expanded: true, failed: false, succeeded: true, activeStep: undefined, completed: new Set(),
      status: "初始化完成", disclosureLabel: "收起初始化进度", available: true, retryingId: null, onRetry() {},
    }, { steps: {} })
  const body = await inEnglish(tree, [expandedName], ["计划调用地址"])
  assertAccessible(body, expandedName, "")
})

test("Native backend-pool selections preserve both available and already-active model names", async () => {
  for (const state of ["available", "active"]) {
    const option = { model: { id: "model", display_name: expandedName, runtime_name: expandedName }, state }
    const tree = await fragment("components/model-management/apim-native-route-create-dialog.tsx",
      code => code.startsWith('<label className="registry-field apim-native-route-model-picker"'), {
        selectedModelId: "model", selectedOption: option, selectedModel: state === "available" ? option.model : null,
        modelItems: [{ value: "model", label: expandedName }], orderedOptions: [option], busy: false, setSelectedModelId() {},
      }, { optionStatus: value => value.state === "active" ? "已添加" : null })
    const body = await inEnglish(tree, [expandedName], ["模型"])
    assert.ok(body.querySelectorAll("*").find(node => node.tag === "SelectValue").textContent.includes(expandedName))
  }
})

test("PR35 multiselect names stay raw while All and fixed option labels remain localizable", async () => {
  const props = { label: "模型", icon: "svg", value: ["one", "two"], onChange() {},
    options: [{ value: "one", label: expandedName }, { value: "two", label: names[1] }] }
  const before = await inEnglish(filters.MultiSelectFilterField(props), [expandedName, names[1]], ["全部"])
  await inEnglish(filters.MultiSelectFilterField({ ...props, value: [] }), [], ["全部"], before)
  await inEnglish(filters.MultiSelectFilterField({ ...props, translateValues: true,
    options: [{ value: "one", label: "已启用" }, { value: "two", label: "已归档" }] }),
  [], ["已启用", "已归档"], before)
})

test("PR35 missing team objects preserve the English fallback without changing the selected id", async () => {
  const tree = present => fragment("data-sources/apim/pages/budget-page.tsx",
    code => code.startsWith('<SelectTrigger aria-label="人员预算团队"'), {
      teamId: "team", teams: present ? [{ id: "team", name: expandedName }] : [],
      selectedTeam: present ? { name: expandedName } : undefined,
    })
  const before = await inEnglish(await tree(true), [expandedName])
  await inEnglish(await tree(false), [], ["全部团队"], before)
})

test("Governance signal rows translate backend descriptions and scope placeholders after name transitions", async () => {
  const tree = dimension => fragment("data-sources/apim/pages/dashboard-page.tsx",
    code => code.startsWith('<button type="button" className="governance-signal-row"'), {
      item: { id: "signal", title: expandedName, description: dimension === "scope"
        ? "1 / 2 次调用失败。" : "单次请求延迟达到规则阈值。",
        dimension, dimension_name: dimension === "scope" ? "当前筛选范围" : expandedName,
        actual_value: 1, threshold_value: 2, detected_at: "2026-12-14" },
      labelId: "signal", onSelect() {}, timezone: "UTC",
    }, { getIntlLocale: () => "en-US", formatUsageTimestamp: () => "" })
  const before = await inEnglish(await tree("request"), [expandedName], ["单次请求延迟达到规则阈值。"])
  const after = await inEnglish(await tree("scope"), [expandedName],
    ["当前筛选范围", "1 / 2 次调用失败。"], before)
  assertAccessible(after, expandedName, "查看信号详情")
})

test("Governance signal dialog dimensions distinguish a fixed scope from a business name", async () => {
  for (const section of ["维度", "作用范围"]) {
    const tree = dimension => fragment("data-sources/apim/pages/dashboard-page.tsx",
      code => code.startsWith(`<div><dt>${section}</dt>`), {
        signal: { dimension, dimension_name: dimension === "scope" ? "当前筛选范围" : expandedName },
        rule: { scope_type: "department" },
      })
    const before = await inEnglish(await tree("request"), [expandedName])
    await inEnglish(await tree("scope"), [], ["当前筛选范围"], before)
  }
})

test("Overview governance cards protect rule names while retaining translated fallback descriptions", async () => {
  await inEnglish(await fragment("data-sources/apim/pages/dashboard-page.tsx",
    code => code.startsWith('<div className="anomaly-list"'), {
      signals: [{ id: "rule", title: expandedName, description: "单次请求延迟达到规则阈值。",
        severity: "warning", actual_value: 1 }],
    }), [expandedName], ["单次请求延迟达到规则阈值。"])
})

test("Leading model summaries preserve model names and translate metric and empty copy", async () => {
  const dashboard = await load("data-sources/apim/pages/dashboard-page.tsx", ["summarizeDistribution"])
  for (const metric of ["tokens", "requests"]) {
    await inEnglish(dashboard.summarizeDistribution([
      { name: expandedName, total_tokens: 10, total_requests: 1 },
    ], metric), [expandedName], ["主导模型"])
  }
  await inEnglish(dashboard.summarizeDistribution([], "tokens"), [], ["暂无模型用量"])
})

test("Candidate providers preserve names while unavailable and removed status suffixes translate", async () => {
  const canvas = await load("components/model-router/router-canvas.tsx", ["CandidateEditor"])
  const props = { node: { candidates: [{ model_id: "model" }] }, onChange() {} }
  const model = { id: "model", display_name: expandedName, model_key: "model-key", provider_name: expandedName,
    capabilities: [], status: "available" }
  const before = await inEnglish(canvas.CandidateEditor({ ...props, models: [model] }), [expandedName])
  const unavailable = await inEnglish(canvas.CandidateEditor({ ...props, models: [], displayModels: [model] }),
    [expandedName], ["不可用"], before)
  await inEnglish(canvas.CandidateEditor({ ...props, models: [], displayModels: [] }),
    [], ["已移除", "不可用"], unavailable)
})

test("Inventory filter chips replace a raw name with a translated multi-selection count", async () => {
  const inventory = await load("components/model-management/model-inventory-filter-menu.tsx", [], {
    "../../lib/model-inventory-filters": { emptyModelFilters: () => ({}), modelInventoryPlatform: () => "generic" },
  })
  const tree = connection => inventory.ModelInventoryFilterChips({
    filters: { family: [], platform: [], capability: [], apim: [], connection, status: [] },
    connections: [{ id: "one", name: expandedName }, { id: "two", name: names[1] }],
    gateways: [], apimInstances: [], onChange() {},
  })
  const before = await inEnglish(tree(["one"]), [expandedName])
  await inEnglish(tree(["one", "two"]), [], ["2 项"], before)
})

test("Application sync targets and model-access chips retain raw names and titles", async () => {
  await inEnglish(await fragment("pages/applications-page.tsx",
    code => code.startsWith("<DropdownMenuItem key={target.id}"), {
      target: { id: "gateway", name: expandedName }, busy: false, disabled: false, onSync() {},
    }), [expandedName])
  await inEnglish(await fragment("pages/applications-page.tsx",
    code => code.startsWith('<div className="application-model-list"'),
    { modelLabels: [expandedName] }), [expandedName])
})

test("Provider filters protect user-defined provider names in current values and options", async () => {
  const tree = providerFilter => fragment("pages/model-management-page.tsx",
    code => code.startsWith("<Select value={providerFilter}"), {
      providerFilter, registry: { providers: [{ id: "provider", name: expandedName }] },
      providers: [{ id: "provider", name: expandedName }], inventoryConnections: [], setProviderFilter() {},
    }, { ProviderInventoryLogo: "svg" })
  const before = await inEnglish(await tree("provider"), [expandedName], ["全部提供方"])
  await inEnglish(await tree("all"), [expandedName], ["全部提供方"], before)
})

test("Text and image invocation results preserve original connection identities", async () => {
  await inEnglish(await fragment("data-sources/apim/pages/dashboard-invocation.tsx",
    code => /^<div>\s*<dt>运行时<\/dt>/.test(code), { result: { runtime: expandedName } }),
  [expandedName], ["运行时"])
  await inEnglish(await fragment("data-sources/apim/pages/image-generation-result.tsx",
    code => code.startsWith('<div className="invoke-image-identity"><dt>运行时</dt>'),
    { result: { runtime: expandedName } }), [expandedName], ["运行时"])
})

test("Model usage ranking tooltips and SVG titles preserve business categories", async () => {
  const tooltip = await fragment("components/model-management/model-usage-detail.tsx",
    code => code.startsWith("<Tooltip cursor={false}") && code.includes("nameFormatter"), {},
    { fullCount: String, getIntlLocale: () => "en-US" })
  const body = await inEnglish(tooltips.FinOpsChartTooltip({ ...tooltip.props.content.props,
    active: true, label: expandedName, payload: [{ name: "value", value: 10 }] }), [expandedName])
  assert.ok(body.textContent.includes("Token"))
  await inEnglish(await fragment("components/model-management/model-usage-detail.tsx",
    code => code.startsWith("<Rectangle {...props} data-ranking-id"), {
      props: { payload: { id: "department", name: expandedName, total_tokens: 10 } },
    }, { fullCount: String }), [expandedName])
})

const namedHealthRuntime = () => ({ id: "runtime", enabled: true, health_message: "recorded", diagnostic: {
  runtime_id: "runtime", status: "available", outcome: "passed", checked_at: "2026-01-01T00:00:00Z",
  configuration_status: "current", selection: { model_name: expandedName, gateway_name: names[1],
    gateway_deployment_id: "gateway", native_gateway_id: "edge" }, http_status: 200,
} })

test("Runtime diagnostic and connection detail text translate outcomes without translating model or gateway names", async () => {
  const runtime = namedHealthRuntime()
  await inEnglish(await fragment("components/model-management/runtime-diagnostic-dialog.tsx",
    (code, node) => node.openingElement.name.name === "p" && code.includes("result"), {
      runtime, result: runtime.diagnostic,
    }, { runtimeHealthDescription: healthLogic.runtimeHealthDescription }),
  [expandedName, names[1]], ["所选模型推理成功", "与检查时记录的调用配置一致"])
  await inEnglish(await fragment("pages/model-management-page.tsx",
    (code, node) => node.openingElement.name.name === "p" && code.includes("effectiveRuntime")
      && /runtimeHealthDescription|RuntimeHealthDescription/.test(code), {
      effectiveRuntime: runtime,
    }, { runtimeHealthDescription: healthLogic.runtimeHealthDescription }),
  [expandedName, names[1]], ["所选模型推理成功"])
})

test("Runtime health hover details preserve names in both connection rows and model availability", async () => {
  const runtime = namedHealthRuntime()
  const common = { runtime, diagnosticMatches: true, checking: false, primaryChecking: false,
    awaitingFirstModel: false, primaryState: "online", diagnostic: runtime.diagnostic, state: "online",
    checkingGatewayDeploymentId: null, gateway: { id: "gateway" } }
  const globals = { runtimeHealthDescription: healthLogic.runtimeHealthDescription,
    runtimeHealthLabels: healthLogic.runtimeHealthLabels, RuntimeHealth: "span",
    runtimeHealthState: healthLogic.runtimeHealthState }
  for (const selector of ["primaryChecking", "diagnosticMatches"]) {
    await inEnglish(await fragment("pages/model-management-page.tsx",
      code => code.startsWith(`<RuntimeHealthTooltip runtime={${selector}`)
        || code.startsWith(`<div className="model-status-cell" title={${selector}`)
          && code.includes("runtimeHealthDescription("),
      common, globals), [expandedName, names[1]], ["所选模型推理成功"])
  }
  await inEnglish(await fragment("components/model-management/model-availability.tsx",
    code => code.startsWith("<div><dt>连接健康</dt>"), { runtime }, globals),
  [expandedName, names[1]], ["连接健康", "所选模型推理成功"])
})

test("Runtime health name segments yield to translated pending copy after a diagnostic is removed", async () => {
  const before = await inEnglish(healthCopy.RuntimeHealthDescription({ runtime: namedHealthRuntime() }),
    [expandedName, names[1]], ["所选模型推理成功"])
  await inEnglish(healthCopy.RuntimeHealthDescription({ runtime: { id: "runtime",
    health_message: `${healthLogic.runtimeDiagnosticPrefix}pending:operation` } }),
  [], ["诊断尚未完成"], before)
})

test("Provider filters translate generic vendor labels but preserve custom provider names across origin changes", async () => {
  const tree = (providerKind, name = expandedName) => {
    const provider = { id: "provider", name, provider_kind: providerKind }
    return fragment("pages/model-management-page.tsx",
      code => code.startsWith("<Select value={providerFilter}"), {
        providerFilter: "provider", registry: { providers: [provider] }, providers: [provider],
        inventoryConnections: [{ provider_id: "provider", name: expandedName, config: {} }],
        setProviderFilter() {},
      }, { ProviderInventoryLogo: "svg" })
  }
  const before = await inEnglish(await tree("anthropic"), [expandedName], ["全部提供方"])
  const fixed = await inEnglish(await tree("openai_compatible"), [], ["其他服务商"], before)
  const labels = fixed.querySelectorAll("*").filter(node => node.getAttribute("title") === "Other provider")
  assert.equal(labels.length, 2)
  for (const label of labels) assert.equal(label.closest("[data-no-localize],.ignore-opencc"), null)
  await inEnglish(await tree("anthropic"), [expandedName], ["全部提供方"], fixed)
  await inEnglish(await tree("anthropic", "其他服务商"), ["其他服务商"], ["全部提供方"], fixed)
})

test("Provider groups retain their accessible id while raw names and fixed vendor labels exchange places", async () => {
  const tree = providerKind => fragment("pages/model-management-page.tsx",
    code => code.startsWith('<section className="connection-provider-group" role="rowgroup"'), {
      provider: { id: "provider", name: expandedName, provider_kind: providerKind, enabled: true },
      providerConnections: [{ provider_id: "provider", name: expandedName, config: {} }],
      collapsed: true, connectionCount: 1, modelCount: 0, toggleProviderGroup() {},
    }, { providerBrand: () => "generic", ProviderInventoryLogo: "svg", providerKindLabels: {} })
  const before = await inEnglish(await tree("anthropic"), [expandedName])
  const fixed = await inEnglish(await tree("openai_compatible"), [], ["其他服务商"], before)
  const nodes = fixed.querySelectorAll("*")
  const group = nodes.find(node => node.getAttribute("role") === "rowgroup")
  const labelledBy = group.getAttribute("aria-labelledby")
  assert.equal(labelledBy, "provider-name-provider")
  const labels = nodes.filter(node => node.getAttribute("id") === labelledBy)
  assert.equal(labels.length, 1)
  assert.equal(labels[0].textContent, "Other provider")
  assert.equal(labels[0].closest("[data-no-localize],.ignore-opencc"), null)
  await inEnglish(await tree("anthropic"), [expandedName], [], fixed)
})

test("Connection provider selections retain name origin through real option projection", async () => {
  const dialog = await load("components/model-management/connection-dialog.tsx", [], {
    "./model-vendor-select": vendorLabels,
    "../brand-logos": { providerBrandFromMetadata: () => "generic", ProviderBrandLogo: "svg" },
  })
  const nodes = node => [node, ...require("react").Children.toArray(node?.props?.children).flatMap(nodes)]
  const tree = providerKind => {
    const provider = { id: "provider", name: expandedName, provider_kind: providerKind, brand_key: "generic" }
    const rendered = dialog.ConnectionDialog({
      registry: { providers: [provider], gateways: [] }, topology: null, topologyLoading: false, topologyError: null,
      runtime: { id: "runtime", name: expandedName, provider_name: expandedName,
        provider_id: "provider", config: {}, runtime_kind: "openai_compatible", enabled: true },
      busy: false, error: null, onClose() {}, onCreate() {}, onUpdate() {},
    })
    const select = nodes(rendered).find(node => node?.type === "Select" && node.props.value === "provider")
    assert.ok(select)
    return select
  }
  const before = await inEnglish(tree("anthropic"), [expandedName])
  const fixed = await inEnglish(tree("openai_compatible"), [], ["其他服务商"], before)
  const labels = fixed.querySelectorAll("*").filter(node => node.getAttribute("title") === "Other provider")
  assert.equal(labels.length, 2)
  for (const label of labels) assert.equal(label.closest("[data-no-localize],.ignore-opencc"), null)
  await inEnglish(tree("anthropic"), [expandedName], [], fixed)
})

test("BudgetKpis keeps Chinese scope names raw and remounts cleanly to fixed fallback", async () => {
  const org = {
    scope_type: "organization", scope_id: "org-1", scope_name: "华东智算组织",
    parent_scope_id: null, budget_mode: "tokens", token_limit: 100000, used_tokens: 100,
    remaining_tokens: 99900, forecast_tokens: 1000, usage_percent: 0.1,
    warning_threshold_percent: 80, status: "healthy",
  }
  const data = { period: "2026-12", coverage: "organization", items: [org], enforcement: [], alerts: [], events: [] }
  const withScope = await inEnglish(budgets.BudgetKpis({ data, scope: org }), ["华东智算组织"])
  assert.ok(!withScope.textContent.includes("华东智算Organization"))
  assert.equal(withScope.querySelectorAll("small")[0].textContent, "华东智算组织")
  const fallback = await inEnglish(budgets.BudgetKpis({ data, scope: undefined }), [], ["1 个组织已配置"], withScope)
  assert.equal(fallback.querySelectorAll("small")[0].closest("[data-no-localize],.ignore-opencc"), null)
  assert.ok(!fallback.querySelectorAll("small")[0].textContent.includes("华东智算"))
})

test("Request trace processing path protects raw business names with data-no-localize", async () => {
  const source = readFileSync(new URL("../../../frontend/src/data-sources/apim/pages/dashboard-page.tsx", import.meta.url), "utf8")
  assert.ok(source.includes("<span key={`raw-${step.label}-${index}`} data-no-localize>{step.label}</span>"))
  assert.ok(source.includes('{ label: "Cloud API 策略", raw: false }'))
  const rawNames = [expandedName, names[0], names[1]]
  const tree = traceSteps => fragment("data-sources/apim/pages/dashboard-page.tsx",
    code => code.startsWith('<div className="trace-path"'), { traceSteps })
  const before = await inEnglish(await tree(rawNames.map(label => ({ label, raw: true }))), rawNames)
  await inEnglish(await tree([{ label: expandedName, raw: true },
    { label: "Cloud API 策略", raw: false }]), [expandedName], ["Cloud API 策略"], before)
})
