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
}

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

const document = { title: "组织", body: null }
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
const budgets = await load("data-sources/apim/pages/budget-page.tsx", ["BudgetHistory", "BudgetRiskPanel"])
const copilotBudgets = await load("data-sources/github-copilot/pages/budget-page.tsx", ["ReviewDialog", "CostCenterReviewDialog"])
const traces = await load("data-sources/apim/pages/dashboard-page.tsx", ["TraceFacts"])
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
  parent.childNodes.push(element)
  render(value.props.render, element)
  render(value.props.children, element)
}

async function inEnglish(tree, names, fixed = []) {
  const body = new Element("body")
  render(tree, body)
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
  }
  return body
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
