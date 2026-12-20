import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createRequire } from "node:module"
import test from "node:test"
import { fileURLToPath } from "node:url"
import { runInNewContext } from "node:vm"
import { cachePolicies } from "../../../frontend/src/api/cache-policies.ts"

import {
  apimGatewayEntries, gatewayEvidence, gatewayPublicationChoices, resolveGatewaySelection,
} from "../../../frontend/src/lib/gateway-topology.ts"
import * as gatewayTopology from "../../../frontend/src/lib/gateway-topology.ts"
import * as gatewayForms from "../../../frontend/src/lib/gateway-forms.ts"
import * as runtimeHealth from "../../../frontend/src/lib/runtime-health.ts"
import { formatTimeAgo } from "../../../frontend/src/lib/time.ts"
import * as publicationConnections from "../../../frontend/src/components/model-management/model-publication-connections.ts"
import * as compatible from "../../../frontend/src/components/model-management/openai-compatible.ts"

class ApiError extends Error {
  constructor(status) { super(`HTTP ${status}`); this.status = status }
}

const frontendRequire = createRequire(new URL("../../../frontend/package.json", import.meta.url))
const { rolldown } = await import(frontendRequire.resolve("rolldown"))
const { QueryClient, QueryObserver } = frontendRequire("@tanstack/react-query")
const filterEntry = fileURLToPath(new URL("../../../frontend/src/lib/model-inventory-filters.ts", import.meta.url))
const filterBundle = await rolldown({ input: filterEntry, platform: "node" })
let modelFilters
try {
  const { output } = await filterBundle.generate({ format: "esm" })
  modelFilters = await import(`data:text/javascript;base64,${Buffer.from(output[0].code).toString("base64")}`)
} finally { await filterBundle.close() }
async function compile(path, expose = []) {
  const entry = fileURLToPath(new URL(path, import.meta.url))
  const bundle = await rolldown({ input: entry, external: path => path !== entry, transform: { jsx: { runtime: "automatic" }, define: { "import.meta.env.VITE_API_BASE_URL": '""' } }, treeshake: false,
    plugins: expose.length ? [{ name: "test-component-exports", load(path) { if (path === entry) return `${readFileSync(entry, "utf8")}\nexport { ${expose.join(", ")} }` } }] : [],
  })
  try { return (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
}
const apiCode = await compile("../../../frontend/src/data-sources/apim/api.ts")
const requestCode = await compile("../../../frontend/src/api/client.ts")
const queryCode = await compile("../../../frontend/src/data-sources/apim/queries.ts")
const onboardingCode = await compile("../../../frontend/src/components/model-management/apim-onboarding-dialog.tsx")
const creationCode = await compile("../../../frontend/src/components/model-management/self-hosted-gateway-dialog.tsx")
const workspaceCode = await compile("../../../frontend/src/components/model-management/apim-gateway-workspace.tsx", ["ApimTable", "GatewayTable", "GatewayChildRow", "InfrastructureActions", "ApimEditor", "GatewayEditor", "GatewayAssociationEditor", "InfrastructureNameEditor", "RemovalDialog", "InfrastructureTableLoading"])
const pageCode = await compile("../../../frontend/src/pages/model-management-page.tsx", ["ModelWorkspace", "ModelRow", "RuntimeDetailView", "modelManagementTabFromUrl", "ConnectionGatewayCell", "ModelTargetGatewayCell", "ConnectionRow", "ConnectionGatewayChildRow", "GatewayCompatibilityRow", "RuntimeHealth"])
const releaseCode = await compile("../../../frontend/src/pages/gateway-releases-page.tsx", ["PublicationFailureNotice", "ChangeColumn"])
const publicationCode = await compile("../../../frontend/src/components/model-management/model-publication-dialog.tsx")
const publicationExports = {}
runInNewContext(publicationCode, { exports: publicationExports, require: name => name === "react/jsx-runtime"
  ? frontendRequire(name) : new Proxy({}, { get: (_target, key) => key }) })
const diagnosticCode = await compile("../../../frontend/src/components/model-management/runtime-diagnostic-dialog.tsx")
const connectionCode = await compile("../../../frontend/src/components/model-management/connection-dialog.tsx")
const applicationCode = await compile("../../../frontend/src/pages/applications-page.tsx", ["ApplicationOrganizationDialog", "ApplicationBudgetDialog", "ApplicationDetailView"])
const traceCode = await compile("../../../frontend/src/data-sources/apim/pages/dashboard-page.tsx")
const invocationCode = await compile("../../../frontend/src/data-sources/apim/pages/dashboard-invocation.tsx")
const imageCode = await compile("../../../frontend/src/data-sources/apim/pages/image-generation-result.tsx")
const sharedCode = await compile("../../../frontend/src/data-sources/apim/pages/dashboard-shared.tsx")
const sharedExports = {}
runInNewContext(sharedCode, { exports: sharedExports, require: name => name === "../../../locales/index"
  ? { getIntlLocale: () => "en-US" } : new Proxy({}, { get: (_target, key) => key }) })
const mobileCode = await compile("../../../frontend/src/hooks/use-mobile.ts")
const bootstrapCode = await compile("../../../frontend/src/lib/gateway-bootstrap.ts")
const vendorCode = await compile("../../../frontend/src/components/model-management/model-vendor-select.tsx")
const vendorExports = {}
runInNewContext(vendorCode, { exports: vendorExports, require: name => name === "react/jsx-runtime"
  ? frontendRequire(name) : new Proxy({}, { get: (_target, key) => key }) })

test("responsive controls use the model-table breakpoint and preserve the default breakpoint", () => {
  for (const breakpoint of [undefined, 761]) {
    const limit = breakpoint ?? 768
    let state, effect, query
    const listeners = new Set()
    const viewport = { innerWidth: limit - 1, matchMedia(value) {
      query = value
      return { addEventListener(_event, listener) { listeners.add(listener) }, removeEventListener(_event, listener) { listeners.delete(listener) } }
    } }
    const exports = {}
    const hooks = { useState: () => [state, value => { state = value }], useEffect(callback) { effect = callback } }
    runInNewContext(mobileCode, { exports, window: viewport, require: () => hooks })
    exports.useIsMobile(breakpoint)
    const cleanup = effect()
    assert.equal(query, `(max-width: ${limit - 1}px)`)
    assert.equal(exports.useIsMobile(breakpoint), true)
    viewport.innerWidth = limit
    for (const listener of listeners) listener()
    assert.equal(exports.useIsMobile(breakpoint), false)
    viewport.innerWidth = limit - 1
    for (const listener of listeners) listener()
    assert.equal(exports.useIsMobile(breakpoint), true)
    cleanup()
    assert.equal(listeners.size, 0)
  }
  const page = readFileSync(new URL("../../../frontend/src/pages/model-management-page.tsx", import.meta.url), "utf8")
  assert.ok(page.includes("const compactLayout = useIsMobile(761)"))
})
const buttonCode = await compile("../../../frontend/src/components/ui/button.tsx")

test("shared button exposes its variant while preserving control props", () => {
  const exports = {}
  const imports = {
    "react/jsx-runtime": frontendRequire("react/jsx-runtime"),
    "@base-ui/react/button": { Button: "ButtonPrimitive" },
    "class-variance-authority": frontendRequire("class-variance-authority"),
    "../../lib/utils": { cn: (...values) => values.filter(Boolean).join(" ") },
  }
  runInNewContext(buttonCode, { exports, require: name => imports[name] })
  for (const variant of [undefined, "default", "outline", "secondary", "ghost", "destructive", "link"]) {
    const button = exports.Button({ variant, disabled: true, title: "Unit action", type: "button" })
    assert.equal(button.type, "ButtonPrimitive")
    assert.equal(button.props["data-variant"], variant ?? "default")
    assert.equal(button.props.disabled, true)
    assert.equal(button.props.title, "Unit action")
    assert.equal(button.props.type, "button")
  }
})

test("request errors unwrap string details but retain structured validation evidence", async () => {
  for (const [body, expected] of [
    ['{"detail":"Identity is not ready"}', "Identity is not ready"],
    ['{"detail":[{"loc":["body","price_source"],"msg":"Invalid"}]}', '{"detail":[{"loc":["body","price_source"],"msg":"Invalid"}]}'],
    ["Upstream unavailable", "Upstream unavailable"], ["", "/unit"],
  ]) {
    const exports = {}
    runInNewContext(requestCode, { exports, fetch: async () => new Response(body, { status: 409 }) })
    await assert.rejects(exports.request("/unit"), error => error.status === 409 && error.message === `API 409: ${expected}`)
  }
})

test("shared form styles cover standalone inputs and variant-aware dialog buttons", () => {
  const stylesheet = frontendRequire("postcss").parse(readFileSync(new URL("../../../frontend/src/styles/finops.css", import.meta.url), "utf8"))
  const rules = new Map()
  stylesheet.walkRules(rule => { for (const selector of rule.selectors) rules.set(selector, Object.fromEntries(rule.nodes.filter(node => node.type === "decl").map(node => [node.prop, node.value]))) })
  assert.equal(rules.get('[data-slot="input"]').height, "28px")
  assert.equal(rules.get('[data-slot="input"][aria-invalid="true"]')["border-color"], "var(--destructive)")
  assert.equal(rules.get('.registry-editor-footer > [data-slot="button"][data-variant="outline"]').background, "var(--background)")
  assert.equal(rules.get('.registry-editor-footer > [data-slot="button"][data-variant="default"]').background, "var(--primary)")
  assert.equal(rules.get(".registry-editor-footer > button:disabled").cursor, "not-allowed")
})

test("publication summaries and budget history retain bounded source layouts", () => {
  const rules = new Map()
  for (const name of ["finops", "model-platform"]) {
    const stylesheet = frontendRequire("postcss").parse(readFileSync(new URL(`../../../frontend/src/styles/${name}.css`, import.meta.url), "utf8"))
    stylesheet.walkRules(rule => {
      const media = rule.parent.type === "atrule" ? `${rule.parent.params}|` : ""
      for (const selector of rule.selectors) rules.set(media + selector, Object.fromEntries(rule.nodes.filter(node => node.type === "decl").map(node => [node.prop, node.value])))
    })
  }
  assert.equal(rules.get(".budget-history-list")["grid-template-columns"], "auto minmax(0, 1fr) minmax(100px, 1.5fr) auto")
  assert.equal(rules.get(".budget-history-list p")["min-width"], "0")
  assert.equal(rules.get(".budget-history-list p")["text-overflow"], "ellipsis")
  assert.equal(rules.get(".publication-connection-summary > div")["align-content"], "start")
  assert.equal(rules.get(".publication-connection-summary dd").color, "var(--foreground)")
  assert.equal(rules.get(".publication-connection-action:focus-visible").color, "var(--foreground)")
  assert.equal(rules.get("(max-width: 640px)|.publication-connection-summary")["grid-template-columns"], "1fr")
})

test("publication status labels wrap without shrinking their icons", () => {
  const stylesheet = frontendRequire("postcss").parse(readFileSync(new URL("../../../frontend/src/styles/model-platform.css", import.meta.url), "utf8"))
  const rules = new Map()
  stylesheet.walkRules(rule => rules.set(rule.selector, Object.fromEntries(rule.nodes.filter(node => node.type === "decl").map(node => [node.prop, node.value]))))
  assert.equal(rules.get(".model-publication-status")["align-items"], "flex-start")
  assert.equal(rules.get(".model-publication-status span")["white-space"], "normal")
  assert.equal(rules.get(".model-publication-status span")["overflow-wrap"], "anywhere")
  assert.equal(rules.get(".model-publication-status > svg")["flex-shrink"], "0")
  assert.equal(rules.get(".publication-model-row")["padding-block"], "8px")
})

test("budget diagnostic clients send only explicit selections with encoded target identity", async () => {
  const calls = []
  const api = apiHarness(async (...args) => { calls.push(args); return {} })
  await api.checkBudgetDelegation("unit/target")
  await api.verifyBudgetExecution("unit/target", "application", "model")
  assert.equal(calls[0][0], "/api/v1/model-management/gateways/unit%2Ftarget/budget-readiness")
  assert.equal(Object.keys(calls[0][1]).length, 0)
  assert.equal(calls[1][0], "/api/v1/model-management/gateways/unit%2Ftarget/budget-execution-verification")
  assert.deepEqual(JSON.parse(JSON.stringify(calls[1][1])), { application_id: "application", model_id: "model" })
})

test("availability clients use no-store reads and exact versioned model and operation commands", async () => {
  const reads = []
  const writes = []
  const api = apiHarness(async (...args) => { reads.push(args); return { items: [] } },
    async (path, payload, method = "POST") => { writes.push({ path, payload, method }); return {} })
  await api.modelAvailability()
  const intent = { enabled: false, expected_revision: 3, idempotency_key: "unit-intent" }
  await api.changeModelAvailability("unit/model", intent)
  await api.retryModelAvailability("unit/operation", 4)
  assert.equal(reads[0][0], "/api/v1/model-management/model-availability")
  assert.equal(reads[0][1].cache, "no-store")
  assert.deepEqual(JSON.parse(JSON.stringify(writes)), [
    { path: "/api/v1/model-management/models/unit%2Fmodel/availability", payload: intent, method: "PUT" },
    { path: "/api/v1/model-management/model-availability/operations/unit%2Foperation/retry", payload: { expected_revision: 4 }, method: "POST" },
  ])
})

test("Trace errors wrap long identities within their grid column", () => {
  const stylesheet = frontendRequire("postcss").parse(readFileSync(new URL("../../../frontend/src/styles/finops.css", import.meta.url), "utf8"))
  const rules = new Map()
  stylesheet.walkRules(rule => rules.set(rule.selector, Object.fromEntries(rule.nodes.filter(node => node.type === "decl").map(node => [node.prop, node.value]))))
  assert.equal(rules.get(".trace-error > div")["min-width"], "0")
  assert.equal(rules.get(".trace-error span")["min-width"], "0")
  assert.equal(rules.get(".trace-error span")["overflow-wrap"], "anywhere")
  assert.equal(rules.get(".trace-error span")["white-space"], "normal")
})

test("Trace status colors require explicit success or failure evidence", () => {
  const css = readFileSync(new URL("../../../frontend/src/styles/finops.css", import.meta.url), "utf8")
  for (const selector of [".trace-row-status", ".trace-detail-hero > span"]) {
    const neutral = css.split(`${selector} {`, 2)[1].split("}", 1)[0]
    assert.ok(neutral.includes("background: var(--muted)"))
    assert.ok(neutral.includes("color: var(--muted-foreground)"))
    const success = css.split(`${selector}.success {`, 2)[1].split("}", 1)[0]
    assert.ok(success.includes("color: var(--success)"))
    const failure = css.split(`${selector}.failed {`, 2)[1].split("}", 1)[0]
    assert.ok(failure.includes("color: var(--destructive)"))
  }
})

test("Trace rows distinguish unknown usage from measured zero and use stable platform identity", () => {
  for (const [status, available, label] of [[504, false, "不可用"], [null, false, "不可用"], [200, true, "0 tokens"]]) {
    const item = { request_id: "request", correlation_id: null, trace_id: "platform:request", timestamp: "2020-01-01T00:00:00Z",
      model_name: "Unit model", status_code: status, platform_outcome: status === 504 ? "failed" : status === 200 ? "succeeded" : "dispatched",
      usage_available: available, total_tokens: 0, estimated_cost: 0 }
    const row = componentHarness("TraceRow", { item, active: true, onClick() {}, costAvailable: available }, { code: traceCode })
    assert.ok(row.find(node => node.type === "small" && node.props.children === label))
    assert.ok(row.find(node => node.type === "span" && node.props.children === (status ?? "未知")))
    if (status == null) assert.ok(!row.find(node => node.props?.className === "trace-row-status success"))
  }
})

test("diagnostic dialog requires explicit eligible selection and allows only one dispatch", () => {
  const submissions = []
  const plan = { options: [{ model_id: "model", gateway_deployment_id: "edge", model_name: "Model", model_key: "alias", gateway_name: "Edge", native_gateway_id: "native" }], access: { status: "ready", missing_actions: [], required_actions: [] } }
  const props = { runtime: { id: "runtime", name: "Connection", enabled: true }, supported: true, busy: false, error: null, result: null, onCheck: value => submissions.push(value), onClose() {} }
  const view = componentHarness("RuntimeDiagnosticDialog", props, { code: diagnosticCode, queryData: { "control-plane": plan } })
  const runButton = () => view.find(node => node.type === "Button" && Array.isArray(node.props.children) && node.props.children[1] === "运行检查")
  assert.equal(runButton().props.disabled, true)
  view.find(node => node.type === "Select").props.onValueChange("model:edge")
  assert.equal(runButton().props.disabled, false)
  const click = runButton().props.onClick
  click()
  click()
  assert.equal(submissions.length, 1)
  assert.equal(submissions[0].model_id, "model")
  assert.equal(submissions[0].gateway_deployment_id, "edge")
  assert.equal(runButton().props.disabled, true)
  for (const options of [{ role: "member" }, { queryData: { "control-plane": { ...plan, access: { ...plan.access, status: "unverified" } } } }]) {
    const blocked = componentHarness("RuntimeDiagnosticDialog", props, { code: diagnosticCode, queryData: { "control-plane": plan }, ...options })
    blocked.find(node => node.type === "Select").props.onValueChange("model:edge")
    assert.equal(blocked.find(node => node.type === "Button" && Array.isArray(node.props.children) && node.props.children[1] === "运行检查").props.disabled, true)
  }
})

test("connection diagnosis distinguishes historical success, policy blocks and changed configuration", () => {
  const checkedAt = new Date(Date.now() - 30 * 86400000).toISOString()
  const runtime = { id: "unit-runtime", enabled: true, health_status: "available", last_checked_at: checkedAt }
  assert.equal(runtimeHealth.runtimeHealthState(runtime), "inconclusive")
  const diagnostic = { runtime_id: runtime.id, status: "available", outcome: "passed", checked_at: checkedAt,
    valid_until: checkedAt, configuration_status: "current" }
  assert.equal(runtimeHealth.runtimeHealthState({ ...runtime, diagnostic }), "online")
  assert.equal(runtimeHealth.runtimeHealthState({ ...runtime, diagnostic: { ...diagnostic, configuration_status: "changed" } }), "changed")
  assert.equal(runtimeHealth.runtimeDiagnostic({ ...runtime, health_message: runtimeHealth.runtimeDiagnosticPrefix + JSON.stringify(diagnostic) }).configuration_status, "unverified")
  const blocked = runtimeHealth.runtimeWithTelemetryHealth({ ...runtime, last_checked_at: null }, [{
    request_source: "runtime-health-check", timestamp: checkedAt, status_code: 403,
    error_message: "model_not_assigned", request_id: "unit-request", correlation_id: "unit-correlation", latency_ms: 1,
  }])
  assert.equal(runtimeHealth.runtimeHealthState(blocked), "blocked")
  assert.equal(runtimeHealth.runtimeHealthState({ ...runtime, enabled: false, diagnostic }), "disabled")
})

test("connection creation waits for registered APIM inventory without replacing explicit choices", () => {
  const writes = []
  const props = { registry: { apim_target_topology_available: true, providers: [], gateways: [{ id: "first", name: "Unit APIM", enabled: true, implementation: "apim" }] }, topology: null, topologyLoading: true, busy: false, error: null, onClose() {}, onCreate: value => writes.push(value), onUpdate() {} }
  const view = componentHarness("ConnectionDialog", props, { code: connectionCode })
  assert.ok(view.find(node => node.props?.role === "status"))
  view.find(node => node.type === "Button" && node.props.children?.at?.(-1) === "添加连接").props.onClick()
  assert.equal(writes.length, 0)
  props.topology = { items: [{ target: { gateway_profile_id: "first" } }] }
  props.topologyLoading = false
  view.all().filter(node => node.type === "Select")[1].props.onValueChange("first")
  const selector = view.find(node => node.type === "Select" && node.props.value === "first")
  assert.equal(selector.props.value, "first")
  assert.equal(selector.props.disabled, false)
  selector.props.onValueChange("removed")
  assert.ok(view.find(node => node.type === "Select" && node.props.value === "removed"))
  const submit = view.find(node => node.type === "Button" && node.props.children?.at?.(-1) === "添加连接")
  submit.props.onClick()
  assert.equal(writes.length, 0)
})

test("compatible connection groups provider identity with its HTTPS endpoint", () => {
  const props = { registry: { providers: [], gateways: [{ id: "target", name: "Unit APIM", enabled: true, implementation: "apim" }] }, busy: false, error: null, onClose() {}, onCreate() {}, onUpdate() {} }
  const view = componentHarness("ConnectionDialog", props, { code: connectionCode })
  view.find(node => node.type === "Select" && !Array.isArray(node.props.items)).props.onValueChange("template:openai_compatible")
  assert.ok(view.find(node => node.props?.className === "openai-compatible-identity-grid"))
  assert.equal(view.find(node => node.props?.htmlFor === "openai-base-url").props.children, "API Base URL")
  assert.ok(view.find(node => node.type === "FieldHelp" && node.props.children.startsWith("选择提供此 API 的服务商")))
  assert.equal(view.find(node => node.type === "Input" && node.props.id === "openai-base-url").props.type, "url")
})

test("connection health renders valid historical timestamps without invalid dates", () => {
  for (const checkedAt of ["2026-09-26T00:00:00Z", "invalid", undefined]) {
    const view = componentHarness("RuntimeHealth", { state: "blocked", checkedAt }, { code: pageCode })
    const timestamp = view.find(node => node.type === "time")
    assert.equal(Boolean(timestamp), checkedAt === "2026-09-26T00:00:00Z")
    if (timestamp) assert.equal(timestamp.props.dateTime, checkedAt)
    assert.ok(view.find(node => node.type === "TriangleAlert"))
  }
})

test("connection row opens diagnostics without an independent default-connection action", () => {
  let checks = 0
  const runtime = { id: "runtime", name: "Connection", runtime_kind: "foundry", enabled: true, is_default: false, config: {}, health_message: null }
  const row = componentHarness("ConnectionRow", { runtime, models: [{ enabled: true }], profiles: [], topology: null,
    busy: false, checking: false, onEdit() {}, onToggle() {}, onDelete() {}, onCheck() { checks++ } }, { code: pageCode })
  assert.equal(row.find(node => node.props?.className === "connection-default-action"), undefined)
  row.find(node => node.props?.title === "连接诊断").props.onClick()
  assert.equal(checks, 1)
})

test("catalogue managers retain the full model view while only Owner gets model write controls", () => {
  const runtime = { id: "connection", name: "Connection", provider_id: "provider", gateway_profile_id: "first",
    brand_key: "microsoft_foundry", runtime_kind: "foundry", enabled: true, config: { auth_strategy: "named_value_api_key" } }
  const registry = { gateways: [{ id: "first", name: "Gateway", implementation: "apim", enabled: true }],
    providers: [{ id: "provider", name: "Foundry", enabled: true }],
    runtimes: [runtime], models: ["alpha", "beta"].map(id => ({ id, model_key: `gpt-${id}`, display_name: id,
      provider_id: "provider", runtime_id: runtime.id, capabilities: ["chat"], enabled: true, publication_id: `publication-${id}` })) }
  for (const role of ["owner", "member"]) {
    const workspace = componentHarness("ModelWorkspace", { readOnly: false, registry, publications: [],
      topology: null, topologyAvailable: true, tab: "models", onOpenAvailability() {} }, { code: pageCode, role })
    const rows = workspace.all().filter(node => node.type?.name === "ModelRow")
    assert.equal(rows.length, 2)
    assert.deepEqual(workspace.all().filter(node => node.props?.["data-tab"]).map(node => node.props["data-tab"]),
      ["models", "connections", "gateways", "apim"])
    assert.equal(workspace.all().some(node => node.props?.["aria-label"] === "操作"), role === "owner")
    const row = componentHarness("ModelRow", { ...rows[0].props, onEdit() {}, onDelete() {}, onRotateCredential() {} },
      { code: pageCode, role })
    assert.equal(Boolean(row.find(node => node.props?.className === "model-edit-action")), role === "owner")
    assert.equal(Boolean(row.find(node => node.props?.className === "model-delete-action")), role === "owner")
    assert.equal(Boolean(row.find(node => node.props?.className === "model-credential-action")), role === "owner")
    assert.equal(typeof row.find(node => node.type === "ModelAvailabilityStatus").props.onOpen, "function")
  }
})

test("connection and compatibility gateway write controls follow Owner authority", () => {
  const runtime = { id: "runtime", name: "Connection", runtime_kind: "foundry", enabled: true,
    is_default: false, config: {}, health_message: null }
  for (const role of ["owner", "member"]) {
    const connection = componentHarness("ConnectionRow", { runtime, models: [{ enabled: true }], profiles: [],
      topology: null, busy: false, checking: false, onEdit() {}, onToggle() {}, onDelete() {}, onCheck() {} },
      { code: pageCode, role })
    assert.equal(Boolean(connection.find(node => node.props?.className === "model-row-actions")), role === "owner")
    const child = componentHarness("ConnectionGatewayChildRow", {
      runtime, gateway: { id: "gateway", nativeId: "managed", name: "Managed", kind: "managed" },
      checking: false, checkingGatewayDeploymentId: null, disabled: false, modelCount: 1, onCheck() {},
    }, { code: pageCode, role })
    assert.equal(Boolean(child.find(node => node.props?.className === "connection-gateway-diagnostic")), role === "owner")
    const gateway = componentHarness("GatewayCompatibilityRow", {
      gateway: { id: "first", name: "Gateway", implementation: "apim", enabled: true, base_url: "https://gateway.example.test" },
      runtimeCount: 0, busy: false, onEdit() {}, onToggle() {}, onDefault() {}, onDelete() {},
    }, { code: pageCode, role })
    assert.equal(Boolean(gateway.find(node => node.props?.className === "model-edit-action")), role === "owner")
    assert.equal(Boolean(gateway.find(node => node.props?.className === "model-delete-action")), role === "owner")
  }
})

test("read-only connection grids retain the provider disclosure track when resized", () => {
  const runtime = { id: "connection", name: "Connection", provider_id: "provider",
    runtime_kind: "foundry", enabled: true, config: {} }
  const registry = { providers: [{ id: "provider", name: "Foundry", provider_kind: "foundry", enabled: true }],
    runtimes: [runtime], gateways: [], models: [] }
  const view = componentHarness("ModelWorkspace", { readOnly: false, registry, publications: [],
    topology: null, topologyAvailable: false, tab: "connections" }, { code: pageCode, role: "member" })
  const table = view.find(node => node.type === "ResizableGridTable")
  const provider = view.find(node => node.props?.className === "connection-provider-heading")
  const headers = view.all().filter(node => node.props?.role === "columnheader")
  assert.equal(table.props.minWidths.length, provider.props.children.length)
  assert.equal(headers.length, provider.props.children.length)
  assert.equal(view.find(node => node.type?.name === "ConnectionRow").props.canManage, false)
})

test("read-only compatibility gateway grids omit the unused action track at both breakpoints", () => {
  const rules = new Map()
  frontendRequire("postcss").parse(readFileSync(new URL("../../../frontend/src/styles/model-platform.css", import.meta.url), "utf8"))
    .walkRules(rule => {
      const media = rule.parent.type === "atrule" ? `${rule.parent.params}|` : ""
      for (const selector of rule.selectors) rules.set(media + selector,
        Object.fromEntries(rule.nodes.filter(node => node.type === "decl").map(node => [node.prop, node.value])))
    })
  const selector = ".model-table.gateways[data-read-only]"
  for (const child of [".model-table-head", ".gateway-api-row"]) {
    assert.equal(rules.get(`${selector} ${child}`)?.["grid-template-columns"],
      "var(--resizable-table-columns, var(--model-table-name-column, minmax(280px, 1.2fr)) minmax(170px, .8fr) minmax(220px, 1fr) var(--model-table-status-width, 100px))")
    assert.equal(rules.get(`(max-width: 760px)|${selector} ${child}`)?.["grid-template-columns"], "minmax(0, 1fr) 100px")
  }
  assert.equal(rules.get(selector)?.["--model-table-min-width"]?.includes("--model-table-actions-width"), false)
  const registry = { providers: [], runtimes: [], models: [], gateways: [
    { id: "gateway", name: "Gateway", implementation: "apim", enabled: true },
  ] }
  for (const role of ["owner", "member"]) {
    const view = componentHarness("ModelWorkspace", { readOnly: false, registry, publications: [],
      topology: null, topologyAvailable: false, tab: "gateways" }, { code: pageCode, role })
    const table = view.find(node => node.type === "ResizableGridTable")
    assert.equal(table.props["data-read-only"], role === "owner" ? undefined : true)
    assert.equal(table.props.minWidths.length, role === "owner" ? 5 : 4)
    assert.equal(view.all().filter(node => node.props?.role === "columnheader").length, table.props.minWidths.length)
  }
})

test("read-only model grids retain only visible column tracks through the full mobile breakpoint", () => {
  const styles = frontendRequire("postcss").parse(readFileSync(new URL("../../../frontend/src/styles/model-platform.css", import.meta.url), "utf8"))
  for (const [breakpoint, visibleColumns] of [[760, [1, 3, 5]], [639, [1, 5]]]) {
    for (const suffix of [".model-table-head", ".model-list-row"]) {
      let rule
      styles.walkRules(candidate => {
        if (candidate.selector.includes(`.model-table.models[data-read-only] ${suffix}`)
          && candidate.parent.type === "atrule"
          && candidate.parent.params.replace(/\s+/g, "") === `(max-width:${breakpoint}px)`) rule = candidate
      })
      assert.ok(rule)
      const grid = rule.nodes.find(node => node.prop === "grid-template-columns").value
      for (let column = 1; column <= 6; column++)
        assert.equal(grid.includes(`--resizable-column-${column}`), visibleColumns.includes(column))
    }
  }
  const registry = { providers: [], runtimes: [], models: [], gateways: [] }
  for (const role of ["owner", "member"]) {
    const view = componentHarness("ModelWorkspace", { readOnly: false, registry, publications: [],
      topology: null, topologyAvailable: false, tab: "models" }, { code: pageCode, role })
    assert.equal(view.find(node => node.type === "ResizableGridTable").props["data-read-only"],
      role === "owner" ? undefined : true)
  }
})

test("runtime detail retains diagnostic and price information without non-Owner write actions", () => {
  const runtime = { id: "runtime", name: "Connection", runtime_kind: "foundry", enabled: true,
    config: {}, health_status: "unknown", health_message: null }
  const registry = { models: [{ id: "model", model_key: "unpriced", runtime_id: runtime.id, enabled: true }] }
  for (const role of ["owner", "member"]) {
    const view = componentHarness("RuntimeDetailView", { runtime, registry, busy: false, checking: false,
      onEdit() {}, onEditModel() {}, onCheck() {}, onToggle() {}, onToggleSidebar() {} }, { code: pageCode, role })
    assert.ok(view.find(node => node.props?.className === "runtime-price-warning"))
    assert.equal(Boolean(view.find(node => node.props?.children === "设置自定义价格")), role === "owner")
    assert.equal(Boolean(view.find(node => node.props?.className === "diagnostic-action")), role === "owner")
  }
})

test("budget verification dialog binds validated candidates and prevents duplicate dispatch", async () => {
  const requests = []
  const registry = { gateways: [{ id: "target", name: "Unit APIM", enabled: true, implementation: "apim" }], runtimes: [{ id: "runtime", enabled: true, gateway_profile_id: "target" }], models: [{ id: "model", display_name: "Unit model", enabled: true, capabilities: ["chat"], runtime_id: "runtime" }] }
  const applications = { items: [{ id: "application", display_name: "Unit app", gateway_profile_id: "target", status: "active", system_managed: false, model_policy_configured: true, allowed_model_ids: ["model"] }] }
  const api = {
    checkBudgetDelegation: async id => ({ gateway_profile_id: id, ready: true, protocol_mode: "paused", checked_at: "2026-10-24T00:00:00Z", checks: [], verification: { application_id: "application", model_ids: ["model"] } }),
    verifyBudgetExecution: async (...selection) => { requests.push(selection); return { actual_status: 200, settled: false, request_id: "unit-request", scopes: [] } },
  }
  const props = { releaseDrawerOpen: false, onReleaseDrawerOpenChange() {} }
  const queryData = { registry, applications, releases: { items: [{ id: "release-b1", gateway_profile_id: "target", gateway_name: "Unit APIM", role: "current" }] } }
  const view = componentHarness("GatewayReleasesPage", props, { code: releaseCode, api, queryData })
  const button = label => view.all().filter(node => node.type === "Button" && Array.isArray(node.props.children) && node.props.children.at(-1) === label).at(-1)
  button("验证预算委托").props.onClick()
  assert.equal(button("联合账本验证").props.disabled, true)
  button("验证预算委托").props.onClick()
  await view.settle()
  assert.equal(button("联合账本验证").props.disabled, false)
  button("联合账本验证").props.onClick()
  assert.equal(button("发送验证请求").props.disabled, true)
  view.find(node => node.type === "Select" && node.props.items?.[0]?.value === "application").props.onValueChange("application")
  view.find(node => node.type === "Select" && node.props.items?.[0]?.value === "model").props.onValueChange("model")
  assert.equal(button("发送验证请求").props.disabled, false)
  button("发送验证请求").props.onClick()
  assert.equal(button("发送验证请求").props.disabled, true)
  await view.settle()
  assert.deepEqual(requests, [["target", "application", "model"]])
  assert.equal(requests.length, 1)
  assert.ok(view.find(node => node.props?.role === "status" && node.props.children?.includes("尚未确认结算")))
  const member = componentHarness("GatewayReleasesPage", props, { code: releaseCode, api, role: "member", queryData })
  assert.equal(member.find(node => node.type === "Button" && node.props.children?.at?.(-1) === "验证预算委托"), undefined)
})

test("release groups separate same-name APIM targets and retain selection when collapsed", () => {
  const items = [
    { id: "release-a1", gateway_profile_id: "target-a", gateway_name: "Unit APIM" },
    { id: "release-b1", gateway_profile_id: "target-b", gateway_name: "Unit APIM" },
    { id: "release-a2", gateway_profile_id: "target-a", gateway_name: "Unit APIM" },
  ]
  const toggled = [], selected = []
  const view = componentHarness("GatewayReleasesPage", { releaseDrawerOpen: false, onReleaseDrawerOpenChange() {} }, { code: releaseCode, queryData: { releases: { items } } })
  view.find(node => node.props?.["aria-controls"] === "gateway-release-group-rail-target-a").props.onClick()
  assert.equal(view.find(node => node.props?.id === "gateway-release-group-rail-target-a").props.hidden, true)
  assert.equal(view.find(node => node.props?.id === "gateway-release-group-rail-target-b").props.hidden, false)
  const target = view.find(node => node.props?.["aria-controls"] === "gateway-release-group-rail-target-a")
  target.props.onClick()
  assert.equal(view.find(node => node.props?.id === "gateway-release-group-rail-target-a").props.hidden, false)
  const row = view.find(node => node.props?.release?.id === "release-b1")
  assert.equal(row.props.selected, true)
  row.props.onSelect()
  assert.equal(view.find(node => node.props?.release?.id === "release-b1").props.selected, true)
})

test("release failure notice uses safe categories and marks unapplied changes as planned", () => {
  const notice = componentHarness("PublicationFailureNotice", {
    publicationId: "unit-publication", failure: {
      code: "publisher_permissions_missing", message: "untrusted raw error",
      stage: "validating", http_status: 403, request_id: "azure-request-id",
      missing_actions: ["Microsoft.ApiManagement/service/backends/write"],
    },
  }, { code: releaseCode })
  assert.ok(notice.find(node => node.type === "p" && node.props.children.includes("Publisher 缺少")))
  assert.ok(notice.find(node => node.type === "code" && node.props.children === "azure-request-id"))
  assert.ok(notice.find(node => node.type === "details"))
  assert.ok(!notice.find(node => node.props?.children === "untrusted raw error"))
  for (const planned of [true, false]) {
    const changes = componentHarness("ChangeColumn", { title: "Models", added: ["model"], removed: [], changed: [], planned }, { code: releaseCode })
    assert.ok(changes.find(node => node.type === "b" && node.props.children === (planned ? "拟新增" : "已新增")))
  }
})

test("model targets use recorded memberships and publication snapshots without default guesses", () => {
  const target = topology({ apim_target_id: "first" })
  const edge = topology({ id: "edge", apim_target_id: "first", native_gateway_id: "edge-native", kind: "self_hosted", display_name: "Docker edge" }).deployments[0]
  target.deployments[0].published_models = [{ id: "another-model" }]
  edge.published_models = [{ id: "model-one" }]
  target.deployments.push(edge)
  const inventory = { items: [target] }
  const model = { id: "model-one" }
  const runtime = { gateway_profile_id: "first" }
  assert.deepEqual(gatewayTopology.modelTargetDetails(model, runtime, profiles, inventory).gateways, [
    { id: "edge", name: "Docker edge", nativeId: "edge-native", kind: "self_hosted" },
  ])
  assert.deepEqual(gatewayTopology.modelTargetDetails(model, runtime, profiles, null).gateways, [])
  edge.published_models_available = false
  assert.deepEqual(gatewayTopology.modelTargetDetails(model, runtime, profiles, inventory).gateways, [])
  edge.published_models_available = true
  edge.deployment.retired_at = "2026-09-26T00:00:00Z"
  assert.deepEqual(gatewayTopology.modelTargetDetails(model, runtime, profiles, inventory).gateways, [])
  const publication = { gateway_profile_id: "first", target_deployments: [{ deployment_id: "edge", native_gateway_id: "edge-native", kind: "self_hosted" }] }
  assert.equal(gatewayTopology.publicationTargetDetails(publication, profiles, inventory).gateways[0].name, "Docker edge")
  edge.deployment.native_gateway_id = "foreign-native"
  assert.equal(gatewayTopology.publicationTargetDetails(publication, profiles, inventory).gateways[0].name, "edge-native")
  assert.deepEqual(gatewayTopology.publicationTargetDetails({ gateway_profile_id: "first" }, profiles, inventory).gateways, [])
})

test("invocation options require model membership and never replace a missing explicit model", () => {
  const model = { id: "model-one", enabled: true, is_default: true, capabilities: ["chat"] }
  assert.equal(gatewayTopology.resolveInvocationModel([model], null, false), model)
  assert.equal(gatewayTopology.resolveInvocationModel([model], "missing", false), undefined)
  assert.equal(gatewayTopology.resolveInvocationModel([model], null, true), undefined)
  const target = topology({ apim_target_id: "first" })
  const entry = target.deployments[0]
  entry.published_models = [{ id: model.id }]
  assert.equal(gatewayTopology.gatewayInvocationChoices(profiles, { items: [target] }, model.id).length, 1)
  entry.published_models_available = false
  assert.equal(gatewayTopology.gatewayInvocationChoices(profiles, { items: [target] }, model.id).length, 0)
  entry.published_models_available = true
  entry.deployment.reachability_state = "unreachable"
  assert.equal(gatewayTopology.gatewayInvocationChoices(profiles, { items: [target] }, model.id)[0].selectable, true)
  target.target.drift_state = "drifted"
  assert.equal(gatewayTopology.gatewayInvocationChoices(profiles, { items: [target] }, model.id)[0].selectable, false)
  entry.deployment.retired_at = "2026-01-01T00:00:00Z"
  assert.equal(gatewayTopology.gatewayInvocationChoices(profiles, { items: [target] }, model.id).length, 0)
})

test("invocation waits for person permissions in every mode and surfaces permission failures", async () => {
  const entities = { organizations: [{ id: "org" }], departments: [{ id: "dept", parent_id: "org" }],
    projects: [{ id: "project", parent_id: "dept" }], agents: [{ id: "agent", parent_id: "project" }],
    users: [{ id: "owner@example.test" }] }
  const models = ["chat", "image_generation", "decision"].flatMap(capability =>
    [true, false].map(assigned => ({ id: `${capability}-${assigned}`, display_name: capability,
      model_key: capability, runtime_id: "runtime", enabled: true, is_default: capability === "chat",
      capabilities: [capability], assignment_required: true,
      ...(capability === "image_generation" ? { image_profile: {} } : {}) })))
  for (const mode of ["chat", "image", "decision"]) {
    const calls = []
    const queryStates = { budgets: { data: undefined, isPending: true, isSuccess: false } }
    const view = componentHarness("AgentInvocation", { entities }, { code: invocationCode, queryStates,
      queryData: { registry: { models, runtimes: [], gateways: [], decision_supported: true,
        image_generation_supported: true, image_configuration_schema_version: 4 } },
      api: { invokeModel: value => calls.push(value), invokeImage: value => calls.push(value),
        invokeDecision: value => calls.push(value) } })
    if (mode !== "chat") view.find(node => node.type === "button" && node.props.children?.[1] === (mode === "image" ? "文生图" : "Decision")).props.onClick()
    view.find(node => node.type === "textarea" && node.props["aria-label"] === (mode === "decision" ? "State" : "Prompt")).props.onChange({ target: { value: "unit prompt" } })
    const target = () => view.find(node => node.type === "Select")
    const submit = () => view.find(node => node.type === "button" && node.props.className === "primary-button")
    assert.equal(target().props.disabled, true)
    assert.equal(view.find(node => node.type === "SelectValue").props.children, "正在读取人员模型权限")
    assert.ok(view.find(node => node.props?.role === "status"))
    assert.ok(!view.find(node => node.props?.role === "alert"))
    assert.equal(submit().props.disabled, true)
    await submit().props.onClick()
    assert.equal(calls.length, 0)

    queryStates.budgets = { data: { items: [{ scope_type: "user", scope_id: entities.users[0].id,
      model_policy_configured: true, allowed_model_ids: models.filter(model => model.id.endsWith("-true")).map(model => model.id) }] },
      isPending: false, isSuccess: true }
    assert.equal(target().props.disabled, false)
    const options = view.all().filter(node => node.type === "SelectItem" && node.props.value.startsWith("model:"))
    assert.equal(options.length, 1)
    const selected = `model:${mode === "image" ? "image_generation" : mode}-true`
    assert.equal(options[0].props.value, selected)
    target().props.onValueChange(selected)
    assert.equal(submit().props.disabled, false)

    queryStates.budgets = { ...queryStates.budgets, isSuccess: false, isError: true,
      error: new Error("Permission lookup unavailable") }
    assert.equal(target().props.disabled, true)
    assert.equal(view.find(node => node.type === "SelectValue").props.children, "人员模型权限读取失败")
    assert.ok(view.find(node => node.type === "div" && node.props.role === "alert"
      && node.props.children.includes("Permission lookup unavailable")))
    assert.equal(submit().props.disabled, true)
    await submit().props.onClick()
    assert.equal(calls.length, 0)
  }
})

test("invocation costs match Trace rounding and retain unpriced results", async () => {
  const entities = { organizations: [{ id: "org" }], departments: [{ id: "dept", parent_id: "org" }],
    projects: [{ id: "project", parent_id: "dept" }], agents: [{ id: "agent", parent_id: "project" }],
    users: [{ id: "owner@example.test" }] }
  for (const [amount, expected] of [[0.0000874, "$0.000087"], [0.0000875, "$0.000088"], [0.0000876, "$0.000088"], [0, "$0.00"], [null, "未计价"]]) {
    const response = { estimated_cost: amount, model: "Unit model", runtime: "Unit runtime", gateway: "apim",
      latency_ms: 100, content: "Unit response", size: "1024x1024", output_format: "png", usage: null }
    const costCell = view => view.find(node => node.type === "div" && node.props.children?.[0]?.type === "dt"
      && node.props.children[0].props.children === "估算成本").props.children[1].props.children
    for (const mode of ["chat", "decision"]) {
      const model = { id: mode, runtime_id: "runtime", model_key: mode, enabled: true,
        assignment_required: false, is_default: true, capabilities: [mode] }
      const view = componentHarness("AgentInvocation", { entities }, { code: invocationCode,
        queryData: { registry: { models: [model], runtimes: [], gateways: [], decision_supported: true } },
        api: { invokeModel: async () => response, invokeDecision: async () => ({ ...response, answers: {} }) } })
      if (mode === "decision") {
        view.find(node => node.type === "button" && node.props.children?.[1] === "Decision").props.onClick()
        view.find(node => node.type === "Select").props.onValueChange("model:decision")
      }
      const submit = view.find(node => node.type === "button" && node.props.className === "primary-button")
      assert.equal(submit.props.disabled, false)
      submit.props.onClick()
      await new Promise(resolve => setImmediate(resolve))
      assert.equal(costCell(view), expected)
    }
    const image = componentHarness("ImageGenerationResult", { result: response, pending: false, available: true }, { code: imageCode })
    assert.equal(costCell(image), expected)
    if (amount !== null) {
      const trace = componentHarness("TraceRow", { item: { estimated_cost: amount, total_tokens: 1, status_code: 200,
        usage_available: true, timestamp: "2026-12-05T00:00:00Z", model_name: "Unit model" },
        costAvailable: true, onClick() {} }, { code: traceCode })
      assert.ok(trace.find(node => node.props?.children === expected))
    }
  }
})

test("subscription settlement-window text requires a measured stale reservation count", () => {
  const application = { id: "application", display_name: "Test", slug: "test", status: "active",
    allowed_model_ids: [], users: [], subscriptions: [], audit: [], user_count: 0,
    usage: { total_tokens: 0, cached_tokens: 0, cache_write_tokens: 0, request_count: 0 },
    budget: { pending_reservation_count: 1, used_tokens: 0, usage_percent: 0 } }
  for (const stale of [null, 0, 1]) {
    const view = componentHarness("ApplicationDetailView", {
      application: { ...application, budget: { ...application.budget, stale_reservation_count: stale } },
      loading: false, refreshing: false, refreshError: false, modelNames: new Map(),
      canManage: false, models: [],
    }, { code: applicationCode })
    const inWindow = view.find(node => node.type === "span" && Array.isArray(node.props.children)
      && node.props.children.includes("预留均在结算窗口内"))
    assert.equal(Boolean(inWindow), stale === 0)
    assert.equal(Boolean(view.find(node => node.type === "b" && node.props.children === 1)), stale === 1)
  }
})

test("Gateway inventory uses Chinese UI labels while preserving resource identities", () => {
  const target = topology({ kind: "self_hosted", native_gateway_id: "unit-edge", display_name: "Customer Gateway", hosting_mode: "docker" })
  const entry = { ...target.deployments[0], target, configuration_endpoint: "https://unit-service.configuration.azure-api.net" }
  const workspace = componentHarness("ApimGatewayWorkspace", {
    mode: "gateways", registry: { models: [], runtimes: [], gateways: profiles },
    topology: { items: [target] }, loading: false, error: null,
    onTabChange() {}, onToggleSidebar() {},
  })
  assert.equal(workspace.find(node => node.type === "h1").props.children, "网关")
  assert.equal(workspace.find(node => node.props?.["data-tab"] === "gateways").props.children[0], "网关")
  const table = componentHarness("GatewayTable", {
    entries: [entry], filtered: false, busy: false, lifecycleAvailable: true, validatingId: null,
    onEdit() {}, onValidate() {}, onChange() {}, onRemove() {},
  })
  const resourceTable = table.find(node => node.type?.name === "ResourceTable")
  assert.deepEqual(Array.from(resourceTable.props.headers), ["网关", "所属 APIM / 模型", "端点", "状态", ""])
  assert.equal(resourceTable.props.label, "自托管网关列表")
  assert.ok(table.find(node => node.type === "b" && node.props.children === "Customer Gateway" && node.props["data-no-localize"] === true))
  assert.ok(table.find(node => node.type === "span" && node.props.children === "配置端点"))
  assert.ok(table.find(node => node.type === "span" && node.props.children === entry.configuration_endpoint && node.props["data-no-localize"] === true))
})

for (const tab of ["models", "connections", "gateways", "apim"]) test(`Management tab labels stay fully localized in ${tab} view`, () => {
  const infrastructure = tab === "gateways" || tab === "apim"
  const props = {
    tab, mode: tab, registry: { models: [], runtimes: [], providers: [], gateways: profiles },
    topology: { items: [topology()], total: 1 }, topologyAvailable: true,
    loading: false, busy: false, notice: null, error: null, publications: [],
    loadingRuntimeHealthIds: new Set(), onTabChange() {}, onToggleSidebar() {},
  }
  const harness = componentHarness(infrastructure ? "ApimGatewayWorkspace" : "ModelWorkspace", props, { code: infrastructure ? workspaceCode : pageCode })
  const labels = harness.all().filter(node => node.props?.["data-tab"]).map(node => node.props.children[0])
  assert.deepEqual(labels, ["模型", "连接", "网关", "APIM 实例"])
})

for (const locale of ["zh-CN", "zh-TW", "en", "ja", "ko"]) test(`Gateway startup duration follows ${locale} without translating secrets`, () => {
  const harness = componentHarness("SelfHostedGatewayBootstrapDialog", {
    deploymentId: "unit-edge", name: "Customer Gateway", onClose() {}, onValidate() {},
  }, { code: creationCode, locale })
  const value = harness.find(node => node.type === "Input" && node.props.type === "number")
  assert.equal(value.props.value, 1)
  assert.equal(value.props.min, 1)
  assert.equal(value.props.max, 24)
  assert.ok(harness.find(node => node.props?.["data-no-localize"] && node.props.children === "Customer Gateway"))
})

test("new Gateway form generates no native identity and requires endpoint control confirmation", () => {
  const form = { display_name: "  New Docker  ", endpoint_url: "https://edge.test/unit/llm", location: " ", hosting_mode: "docker", release_gate: "required", endpoint_control_confirmed: false }
  assert.equal(gatewayForms.gatewayCreateFormValid(form), false)
  form.endpoint_control_confirmed = true
  assert.deepEqual(gatewayForms.gatewayCreateFormPayload(form), {
    display_name: "New Docker", endpoint_url: form.endpoint_url, location: null,
    hosting_mode: "docker", release_gate: "required", endpoint_control_confirmed: true,
  })
  assert.equal(gatewayForms.gatewayCreateFormValid({ ...form, endpoint_url: "http://edge.test" }), false)
  assert.equal(gatewayForms.gatewayCreateFormValid({ ...form, display_name: " " }), false)
  assert.equal("native_gateway_id" in gatewayForms.gatewayCreateFormPayload({ ...form, native_gateway_id: "injected" }), false)
})

test("Gateway creation uses an idempotency header and bootstrap is never cacheable", async () => {
  const requests = []
  const api = apiHarness(async (...args) => { requests.push(args); return {} })
  const payload = { display_name: "New Docker", endpoint_url: "https://edge.test", endpoint_control_confirmed: true }
  await api.createSelfHostedGateway("target", payload, "request-uuid")
  assert.equal(requests[0][0], "/api/v1/model-management/apim-targets/target/self-hosted-gateway-provisions")
  assert.equal(requests[0][1].headers["Idempotency-Key"], "request-uuid")
  assert.deepEqual(JSON.parse(requests[0][1].body), payload)
  await api.requestGatewayBootstrap("deployment", { expires_in_hours: 24, endpoint_control_confirmed: true }, new AbortController().signal)
  assert.equal(api.sensitiveRequests.length, 1)
  assert.deepEqual(api.sensitiveRequests[0], requests[1])
  assert.deepEqual(JSON.parse(requests[1][1].body), { expires_in_hours: 24, endpoint_control_confirmed: true })
})

function componentHarness(exportName, props, { operation = null, queryData = {}, queryStates = {}, mutationPending = false, code = workspaceCode, api = {}, role = "owner", locale = "en-US", globals = {}, client = null } = {}) {
  if (["ModelWorkspace", "ModelRow", "ConnectionRow", "ConnectionGatewayChildRow", "GatewayCompatibilityRow", "RuntimeDetailView"].includes(exportName))
    props = { canManage: role === "owner", ...props }
  if (exportName === "ModelWorkspace") props = { checkingRuntimeIds: new Set(), availabilityByModel: new Map(), ...props }
  const slots = []
  let cursor = 0
  const effects = []
  const syncCalls = []
  const pendingMutations = []
  const mutationVariables = []
  const queries = []
  const invalidations = []
  const queryWrites = []
  const queryClient = client ?? { cancelQueries: async () => {}, setQueryData(...values) { queryWrites.push(values) }, getQueriesData() { return [] }, invalidateQueries(options) { invalidations.push(options.queryKey); return Promise.resolve() } }
  const imports = {
    react: {
      useId: () => "unit-gateway",
      useMemo: calculate => calculate(),
      useEffect: callback => effects.push(callback),
      useState(initial) {
        const index = cursor++
        if (!(index in slots)) slots[index] = typeof initial === "function" ? initial() : initial
        return [slots[index], value => { slots[index] = typeof value === "function" ? value(slots[index]) : value }]
      },
      useRef(initial) {
        const index = cursor++
        if (!(index in slots)) slots[index] = { current: initial }
        return slots[index]
      },
    },
    "react/jsx-runtime": frontendRequire("react/jsx-runtime"),
    "@tanstack/react-query": {
      useQueryClient: () => queryClient,
      useQuery: options => {
        queries.push(options)
        const key = options.queryKey.includes("apim-onboarding") ? "onboarding"
          : options.queryKey.includes("self-hosted-gateway-provisions") ? "provisions" : options.queryKey[0]
        return { data: Object.hasOwn(queryData, key) ? queryData[key] : operation, error: null, isPending: false, isSuccess: true, refetch() {}, ...queryStates[key] }
      },
      useMutation: options => {
        const index = cursor++
        if (!(index in slots)) slots[index] = { pending: false, error: null }
        const state = slots[index]
        const mutateAsync = async value => {
            state.pending = true
            state.variables = value
            mutationVariables.push(value)
            try {
              const result = await options.mutationFn(value, { client: queryClient })
              state.data = result
              await options.onSuccess?.(result, value)
              return result
            } catch (error) { state.error = error; throw error }
            finally { state.pending = false; await options.onSettled?.() }
        }
        return { isPending: mutationPending || state.pending, error: state.error, data: state.data, variables: state.variables,
          reset() { state.error = null; state.data = undefined }, mutateAsync,
          mutate: value => {
            syncCalls.push(options)
            const pending = mutateAsync(value)
            pendingMutations.push(pending)
            void pending.catch(() => {})
          },
        }
      },
    },
    "../../data-sources/apim/api": { dataSource: api, requestGatewayBootstrap: api.requestGatewayBootstrap },
    "../../data-sources/apim/queries": {
      finopsKeys: { registry: ["registry"], apimTargets: ["targets"], apimOnboarding: ["onboarding"], selfHostedGatewayProvisions: ["provisions"], gatewayReleaseOperation: id => ["operation", id] },
      finopsQueries: {
        gatewayReleaseOperation: id => ({ queryKey: ["operation", id] }),
        apimOnboarding: () => ({ queryKey: ["onboarding"] }),
        selfHostedGatewayProvisions: () => ({ queryKey: ["provisions"] }),
        selfHostedGatewayRemoval: id => ({ queryKey: ["removal", id] }),
      },
      storeGatewayDeployment: async () => {},
      storeGatewayDeploymentName: async () => {},
      storeGatewayName: async () => {},
      storeRegistry: async () => {},
      storeApimTarget: async () => {},
    },
    "../../lib/gateway-topology": gatewayTopology,
    "../api": { dataSource: api },
    "../queries": {
      finopsKeys: { budgets: period => ["budgets", period] },
      finopsQueries: { registry: () => ({ queryKey: ["registry"] }),
        assignedModelRouters: id => ({ queryKey: ["routers", id] }),
        apimTargetTopologies: () => ({ queryKey: ["topology"] }) },
      invalidateFinOps: async () => {},
    },
    "../../../providers/auth-provider": { useAuth: () => ({ user: { role, email: "owner@example.test" } }) },
    "./model-publication-connections": publicationConnections,
    "./openai-compatible": compatible,
    "./model-vendor-select": vendorExports,
    "../brand-logos": new Proxy({ providerBrandFromMetadata: () => "generic", gatewayBrandFromIdentity: () => "apim" }, { get: (target, name) => target[name] ?? name }),
    "../../lib/gateway-forms": gatewayForms,
    "../../lib/runtime-health": runtimeHealth,
    "../lib/runtime-health": runtimeHealth,
    "../lib/time": { formatTimeAgo },
    "../lib/pricing": { hasModelPrices: () => false },
    "../locales/index": { useLocale: () => ({ locale }), getIntlLocale: () => locale },
    "../locales": { getIntlLocale: () => locale },
    "./dashboard-shared": {
      queryError: error => error.message,
      formatLatency: sharedExports.formatLatency,
      compact: new Intl.NumberFormat("en-US"),
      currency: new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }),
      requestCost: sharedExports.requestCost,
    },
    "../lib/model-inventory-filters": modelFilters,
    "../hooks/use-mobile": { useIsMobile: () => false },
    "../../providers/auth-provider": { useAuth: () => ({ user: { role } }) },
    "../providers/auth-provider": { useAuth: () => ({ user: { role } }) },
    "../data-sources/apim/api": { dataSource: api, ApiError, usageWindow: () => ({
      from: "2026-01-01T00:00:00Z", to: "2026-02-01T00:00:00Z",
    }) },
    "../../api/client": { ApiError },
    "../data-sources/apim/queries": { ...queryHarness(), finopsQueries: {
      entities: () => ({ queryKey: ["entities"] }),
      executiveOverview: () => ({ queryKey: ["overview"] }),
      usageActivity: () => ({ queryKey: ["activity"] }),
      distribution: () => ({ queryKey: ["distribution"] }),
      requests: () => ({ queryKey: ["requests"] }),
      registry: () => ({ queryKey: ["registry"] }),
      gatewayApplications: () => ({ queryKey: ["applications"] }),
      gatewayReleases: () => ({ queryKey: ["releases"] }),
      gatewayRelease: () => ({ queryKey: ["detail"] }),
      gatewayReleaseRollbackPreview: () => ({ queryKey: ["rollback"] }),
      gatewayReleaseOperation: () => ({ queryKey: ["operation"] }),
    } },
    "../../locales": { useLocale: () => ({ locale }), translateForLocale: async value => value },
    "../../providers/timezone-provider": { useTimezone: () => ({ timezone: "UTC" }) },
    "../providers/timezone-provider": { useTimezone: () => ({ timezone: "UTC" }) },
    "../components/brand-logos": new Proxy({ providerBrandFromIdentity: () => "generic", providerBrandFromMetadata: () => "generic", gatewayBrandFromIdentity: () => "generic" }, { get: (target, name) => target[name] ?? name }),
    "../components/model-management/apim-gateway-workspace": { MODEL_MANAGEMENT_TABS: ["models", "connections", "gateways", "apim"] },
    "../components/model-management/model-publication-dialog": {
      publicationCapabilityMessage: profile => `capability ${profile}`,
      publicationFailureMessage: publicationExports.publicationFailureMessage,
    },
    "../components/model-management/model-vendor-select": vendorExports,
    "../components/model-management/model-usage-detail": {
      modelDetailHref: id => `/?page=models&model=${id}`, openModelDetailLink() {},
    },
    "../components/model-management/model-availability": {
      useModelAvailabilityCommand: () => ({ submitting: false, inFlight: false, change() {} }),
      ModelAvailabilityStatus: "ModelAvailabilityStatus", ModelAvailabilitySwitch: "ModelAvailabilitySwitch",
    },
    "../components/finops/chart-legend": { useSeriesToggle: () => ({ hiddenSeries: [], toggleSeries() {} }) },
    "../components/finops/usage-activity-card": { aggregateActivity: () => [] },
    "../components/ui/use-resizable-pane": { useResizablePane: () => ({ width: 336, minWidth: 272, maxWidth: 460 }) },
  }
  const bootstrapExports = {}
  runInNewContext(bootstrapCode, { exports: bootstrapExports, URL, Blob, ...globals })
  imports["../../lib/gateway-bootstrap"] = bootstrapExports
  const onboardingExports = {}
  runInNewContext(onboardingCode, { exports: onboardingExports,
    require: name => imports[name] ?? new Proxy({}, { get: (_target, key) => key }),
  })
  imports["./apim-onboarding-dialog"] = onboardingExports
  const creationExports = {}
  runInNewContext(creationCode, { exports: creationExports, crypto: { randomUUID: () => "unit-request-id" }, AbortController, URL, Blob,
    require: name => imports[name] ?? new Proxy({}, { get: (_target, key) => key }),
  })
  imports["./self-hosted-gateway-dialog"] = creationExports
  const exports = {}
  runInNewContext(code, { exports, Set, URL, URLSearchParams, Blob, AbortController, AbortSignal, Error, crypto: { randomUUID: () => "unit-request-id" }, window: { location: { href: "http://localhost/?tab=apim&release=release-b1", search: "?release=release-b1" }, history: { replaceState() {} } }, ...globals,
    require: name => imports[name] ?? (name.endsWith("/gateway-topology") ? gatewayTopology : new Proxy({}, { get: (_target, key) => key })),
  })
  const nodes = value => Array.isArray(value) ? value.flatMap(nodes)
    : value && typeof value === "object" ? [value, ...nodes(value.type === "Dialog" && value.props.open === false ? null
      : value.type?.name === "InfrastructureTableError" ? value.type(value.props) : value.props?.children)] : []
  const render = () => { cursor = 0; queries.length = 0; return exports[exportName](props) }
  const settle = async () => {
    let settled = 0
    while (settled < pendingMutations.length) {
      const current = pendingMutations.slice(settled)
      settled += current.length
      await Promise.allSettled(current)
    }
  }
  return { props, syncCalls, effects, mutationVariables, queries, queryWrites, invalidations, nodes, render, settle, all: () => nodes(render()), find: predicate => nodes(render()).find(predicate),
    field: label => nodes(nodes(render()).find(node => node.type?.name === "Field" && node.props.label === label)).find(node => node.type === "Input") }
}

function apiHarness(request, writeJson = request) {
  const exports = {}
  const sensitiveRequests = []
  runInNewContext(apiCode, { exports, require: name => name.includes("api/client")
    ? { request, requestSensitiveJson: (...args) => { sensitiveRequests.push(args); return request(...args) }, writeJson, ApiError } : {} })
  return { ...exports.dataSource, requestGatewayBootstrap: exports.requestGatewayBootstrap, sensitiveRequests }
}
function queryHarness() {
  const exports = {}
  const imports = {
    "@tanstack/react-query": { queryOptions: options => options, infiniteQueryOptions: options => options },
    "../../api/cache-policies": { cachePolicies },
    "./api": { dataSource: {} },
  }
  runInNewContext(queryCode, { exports, require: name => imports[name] ?? {} })
  return exports
}

test("APP-08: organization changes refresh audit and tag details without a page reload", async () => {
  const { finopsKeys } = queryHarness()
  for (const organizationId of ["", "organization-next"]) {
    const application = { id: "application", organization_id: "organization-original", audit: Array.from({ length: 9 }, (_, index) => ({ id: `audit-${index}` })) }
    const updated = { ...application, organization_id: organizationId || null,
      tags: { team: "changed" }, audit: [...application.audit, { id: "organization-saved" }] }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const key = finopsKeys.gatewayApplication(application.id)
    client.setQueryData(key, application)
    const observer = new QueryObserver(client, { queryKey: key, queryFn: async () => updated, staleTime: Infinity })
    const unsubscribe = observer.subscribe(() => {})
    try {
      const view = componentHarness("ApplicationOrganizationDialog", { application, onClose() {}, onSaved() {} }, {
        code: applicationCode, client,
        queryData: { entities: { organizations: [{ id: "organization-next", name: "Next" }] } },
        api: { updateGatewayApplicationOrganization: async () => ({ organization_id: updated.organization_id, projected: true }) },
      })
      view.find(node => node.type === "Select").props.onValueChange(organizationId)
      view.find(node => node.type === "form").props.onSubmit({ preventDefault() {} })
      await view.settle()
      assert.equal(client.getQueryData(key).audit.length, 10)
      assert.equal(client.getQueryData(key).tags.team, "changed")
    } finally { unsubscribe(); client.clear() }
  }
})

test("APP-08: budget saves retain the audit returned with the new detail", async () => {
  const { finopsKeys } = queryHarness()
  const application = { id: "application", budget: null, audit: [{ id: "before" }] }
  const updated = { ...application, budget: { token_limit: 100000 }, audit: [...application.audit, { id: "budget-saved" }] }
  const client = new QueryClient()
  const key = finopsKeys.gatewayApplication(application.id)
  client.setQueryData(key, application)
  try {
    const view = componentHarness("ApplicationBudgetDialog", { application, open: true, writeAvailable: true, onOpenChange() {} }, {
      code: applicationCode, client, api: { updateGatewayApplicationBudget: async () => updated },
    })
    view.find(node => node.type === "form").props.onSubmit({ preventDefault() {} })
    await view.settle()
    assert.equal(client.getQueryData(key).audit.length, 2)
  } finally { client.clear() }
})

const profiles = [{ id: "first", name: "First", implementation: "apim", enabled: true, is_default: true, base_url: "https://first.example.test" }]
function topology(changes = {}) {
  return {
    target: { gateway_profile_id: "first", api_id: "unit-api", service_name: "unit-service", drift_state: "in_sync", capabilities: { self_hosted_gateway: "supported" } },
    deployments: [{ deployment: {
      id: "managed", native_gateway_id: "managed", kind: "managed", display_name: "Managed",
      retired_at: null, declared_state: "present", reachability_state: "reachable",
      endpoint_url: "https://first.example.test", last_probe_at: "2026-09-23T00:00:00Z",
      release_gate: "required", ...changes,
    }, inventory: { associated_api_ids: ["UNIT-API"] }, published_models: [] }],
  }
}

test("private design has four ordered tabs and a separate self-hosted inventory", () => {
  const workspace = componentHarness("ApimGatewayWorkspace", { mode: "apim", registry: { models: [], runtimes: [], gateways: profiles }, topology: { items: [] }, loading: false })
  assert.deepEqual(workspace.all().filter(node => node.props?.["data-tab"]).map(node => node.props["data-tab"]), ["models", "connections", "gateways", "apim"])
  const target = topology({ apim_target_id: "first" })
  target.deployments.push(topology({ id: "edge", native_gateway_id: "edge", kind: "self_hosted", endpoint_url: null, declared_state: "unknown" }).deployments[0])
  target.deployments.push(topology({ id: "retired", kind: "self_hosted", retired_at: "2026-09-23T00:00:00Z" }).deployments[0])
  assert.deepEqual(gatewayTopology.gatewayEntries({ items: [target] }).map(entry => entry.deployment.id), ["edge"])
  assert.deepEqual(gatewayTopology.gatewayEntries(null), [])
})

test("registry preserves strict backend topology and self-hosted capability flags", async () => {
  for (const enabled of [true, false, undefined, "true"]) {
    const registry = await apiHarness(async path => path.endsWith("/apim-targets") ? { items: [], total: 0 } : ({ providers: [], gateways: [], runtimes: [], models: [],
      apim_target_topology_available: enabled, self_hosted_gateway_enabled: enabled, apim_target_topology: null,
    })).registry()
    assert.equal(registry.apim_target_topology_available, enabled === true)
    assert.equal(registry.self_hosted_gateway_enabled, enabled === true)
  }
})

for (const mode of ["gateways", "apim"]) test(`source workspace renders four real tabs in ${mode} view`, () => {
  const changes = []
  const target = topology()
  target.deployments.push(topology({ id: "edge", kind: "self_hosted" }).deployments[0])
  const harness = componentHarness("ApimGatewayWorkspace", {
    mode, registry: { models: [], runtimes: [], gateways: profiles, self_hosted_gateway_enabled: true },
    topology: { items: [target], total: 1, resource_lifecycle_available: true },
    loading: false, error: null, onTabChange: value => changes.push(value), onToggleSidebar() {},
  }, { code: workspaceCode })
  const tabs = harness.all().filter(node => node.props?.["data-tab"])
  assert.deepEqual(tabs.map(node => node.props["data-tab"]), ["models", "connections", "gateways", "apim"])
  assert.equal(tabs.at(-1).props.children[0], "APIM 实例")
  tabs.at(-1).props.onClick()
  assert.deepEqual(changes, ["apim"])
  const table = harness.find(node => node.type?.name === (mode === "apim" ? "ApimTable" : "GatewayTable"))
  assert.ok(table)
  if (mode === "gateways") assert.deepEqual(table.props.entries.map(entry => entry.deployment.id), ["edge"])
  assert.equal(harness.find(node => node.type === "ManagementCredentialDialog"), undefined)
})

for (const mode of ["gateways", "apim"]) test(`Gateway creation stays inside its own list item in ${mode} view`, () => {
  const creation = {
    id: "creation", gateway_profile_id: "first", operation_kind: "self_hosted_gateway_provision",
    status: "queued", worker_available: true, checkpoint: {},
    semantic_preview: { native_gateway_id: "turnstile-unit", configuration: {
      display_name: "New Docker Gateway", endpoint_url: "https://edge.example.test/unit-api",
      hosting_mode: "docker",
    } },
  }
  const harness = componentHarness("ApimGatewayWorkspace", {
    mode, registry: { models: [], runtimes: [], gateways: profiles, self_hosted_gateway_enabled: true },
    topology: { items: [topology()], total: 1, resource_lifecycle_available: true, self_hosted_gateway_provisioning_available: true },
    loading: false, error: null, onTabChange() {}, onToggleSidebar() {},
  }, { queryData: { provisions: { items: [creation] } } })
  assert.equal(harness.find(node => node.type?.name === "SelfHostedGatewayProvisionProgress"), undefined)
  assert.equal(harness.queries.find(query => query.queryKey.includes("self-hosted-gateway-provisions")).enabled, mode === "gateways")
  if (mode === "gateways") {
    const table = harness.find(node => node.type?.name === "GatewayTable")
    assert.deepEqual(table.props.provisionItems.map(item => item.operation.id), ["creation"])
    const content = componentHarness("GatewayTable", table.props)
    assert.equal(content.all().filter(node => node.type?.name === "SelfHostedGatewayProvisionProgress").length, 1)
    assert.equal(content.find(node => node.type?.name === "InfrastructureEmpty"), undefined)
    assert.equal(harness.find(node => node.props?.["data-tab"] === "gateways").props.children[1].props.children, 1)
    assert.equal(harness.find(node => node.type === "footer").props.children, "共 1 个网关")
  } else {
    assert.ok(harness.find(node => node.type?.name === "ApimTable"))
    assert.equal(harness.find(node => node.type?.name === "GatewayTable"), undefined)
  }
})

test("Gateway creation shares inventory search and never duplicates or resurrects completed rows", () => {
  const target = topology()
  target.deployments.push(topology({ id: "edge", native_gateway_id: "turnstile-unit", kind: "self_hosted", provisioning_operation_id: "creation", display_name: "Docker edge" }).deployments[0])
  const current = {
    id: "creation", gateway_profile_id: "first", operation_kind: "self_hosted_gateway_provision", status: "queued", worker_available: true,
    checkpoint: {}, semantic_preview: { deployment_id: "edge", native_gateway_id: "turnstile-unit", configuration: {
      display_name: "New Docker", endpoint_url: "https://new.example.test", hosting_mode: "docker",
    } },
  }
  target.deployments[1].deployment.provisioning_operation_id = null
  const queryData = { provisions: { items: [current] } }
  const props = {
    mode: "gateways", registry: { models: [], runtimes: [], gateways: profiles, self_hosted_gateway_enabled: true },
    topology: { items: [target], resource_lifecycle_available: true, self_hosted_gateway_provisioning_available: true },
    loading: false, error: null, onTabChange() {}, onToggleSidebar() {},
  }
  const harness = componentHarness("ApimGatewayWorkspace", props, { queryData })
  const table = () => harness.find(node => node.type?.name === "GatewayTable")
  const count = () => harness.find(node => node.props?.["data-tab"] === "gateways").props.children[1].props.children
  assert.equal(table().props.provisionItems.length, 1)
  assert.equal(table().props.entries.length, 1)
  assert.equal(count(), 2)
  harness.find(node => node.type === "ExpandableSearch").props.onChange("no-match")
  assert.equal(table().props.provisionItems.length, 0)
  assert.equal(harness.find(node => node.type === "footer").props.children, "共 0 个网关")
  assert.equal(count(), 2)
  harness.find(node => node.type === "ExpandableSearch").props.onChange("unit-service")
  assert.equal(table().props.provisionItems.length, 1)
  current.status = "succeeded"
  current.checkpoint = { deployment_id: "edge" }
  assert.equal(table().props.provisionItems.length, 0)
  assert.equal(table().props.entries.length, 1)
  assert.equal(count(), 1)
  target.deployments = target.deployments.filter(item => item.deployment.id !== "edge")
  assert.equal(table().props.provisionItems.length, 0)
  assert.equal(table().props.entries.length, 0)
  assert.equal(count(), 0)
  current.status = "failed"
  const member = componentHarness("ApimGatewayWorkspace", props, { queryData, role: "member" })
  assert.equal(member.find(node => node.type?.name === "GatewayTable").props.provisionItems.length, 0)
})

test("Gateway creation status, steps and retry errors belong to its own table item", async () => {
  const retries = []
  const operation = {
    id: "creation", gateway_profile_id: "first", status: "failed", worker_available: true,
    checkpoint: { apim_gateway_created: true }, error_message: "API association failed",
    semantic_preview: { native_gateway_id: "turnstile-unit", configuration: {
      display_name: "Docker edge", endpoint_url: "https://edge.example.test", hosting_mode: "docker",
    } },
  }
  const props = { item: { operation, target: topology() }, available: true }
  const harness = componentHarness("SelfHostedGatewayProvisionProgress", props, { code: creationCode, api: {
    retrySelfHostedGatewayProvision: async id => { retries.push(id); throw new Error("Retry rejected") },
  } })
  const item = harness.render()
  assert.equal(item.props.role, "rowgroup")
  assert.ok(item.props.className.split(" ").includes("connection-provider-group"))
  assert.equal(item.props["data-operation-id"], "creation")
  const rows = harness.all().filter(node => node.props?.role === "row")
  assert.equal(rows.length, 2)
  assert.equal(harness.nodes(rows[0]).filter(node => node.props?.role === "cell").length, 5)
  assert.equal(harness.nodes(rows[0]).find(node => node.props?.role === "status").props.children.props.children[1], "创建失败")
  assert.equal(harness.nodes(rows[1]).find(node => node.props?.role === "alert").props.children, "API association failed")
  assert.deepEqual(harness.nodes(rows[1]).filter(node => node.type === "li").map(node => node.props["data-complete"]), [true, false, false])
  const retry = () => harness.find(node => node.props?.["aria-label"] === "重试创建")
  await retry().props.onClick()
  assert.deepEqual(retries, ["creation"])
  assert.equal(harness.find(node => node.props?.role === "alert").props.children, "Retry rejected")
  props.available = false
  assert.equal(retry().props.disabled, true)
  operation.status = "queued"
  operation.worker_available = false
  operation.error_message = null
  props.error = null
  assert.equal(retry(), undefined)
  assert.equal(harness.find(node => node.props?.role === "status").props.children.props.children[1], "创建已排队，工作进程当前不可用")
})

test("Gateway creation completion cannot open a dialog or notice across tabs", () => {
  const current = { id: "creation", gateway_profile_id: "first", status: "queued", checkpoint: {}, semantic_preview: { native_gateway_id: "turnstile-unit", configuration: { display_name: "New Docker" } } }
  const props = { mode: "gateways", registry: { models: [], runtimes: [], gateways: profiles, self_hosted_gateway_enabled: true }, topology: { items: [topology()], self_hosted_gateway_provisioning_available: true, resource_lifecycle_available: true }, loading: false, error: null, onTabChange() {}, onToggleSidebar() {} }
  const harness = componentHarness("ApimGatewayWorkspace", props, { queryData: { provisions: { items: [current] } } })
  harness.render()
  harness.effects.splice(0).forEach(effect => effect())
  props.mode = "apim"
  current.status = "succeeded"
  current.checkpoint = { deployment_id: "edge" }
  harness.render()
  harness.effects.splice(0).forEach(effect => effect())
  assert.equal(harness.find(node => node.type?.name === "SelfHostedGatewayBootstrapDialog"), undefined)
  assert.equal(harness.find(node => node.props?.className === "registry-notice smh-notice"), undefined)
  assert.deepEqual(harness.invalidations, [])
  props.mode = "gateways"
  harness.render()
  harness.effects.splice(0).forEach(effect => effect())
  assert.equal(harness.find(node => node.type?.name === "SelfHostedGatewayBootstrapDialog"), undefined)
  assert.equal(harness.find(node => node.props?.className === "registry-notice smh-notice"), undefined)
  assert.deepEqual(harness.invalidations, [["registry"]])
})

test("Connection access names the exact APIM and only its models' published gateways", () => {
  const target = topology({ apim_target_id: "first" })
  target.deployments[0].published_models = [{ id: "model-one" }]
  const edge = topology({ id: "edge", apim_target_id: "first", native_gateway_id: "edge-native", kind: "self_hosted", display_name: "Docker edge" }).deployments[0]
  edge.published_models = [{ id: "another-connection-model" }]
  target.deployments.push(edge)
  const foreign = topology({ id: "foreign", kind: "self_hosted", display_name: "Other APIM edge" })
  foreign.target.gateway_profile_id = "another-target"
  foreign.deployments[0].published_models = [{ id: "model-one" }]
  const props = { runtime: { id: "runtime-one", gateway_profile_id: "first", gateway_name: "Azure API Management" }, profiles, models: [{ id: "model-one", runtime_id: "runtime-one" }], topology: { items: [target, foreign] } }
  const harness = componentHarness("ConnectionTargetGatewayCell", props, { code: pageCode })
  const summary = () => gatewayTopology.connectionTargetDetails(props.runtime, props.models, props.profiles, props.topology)
  assert.equal(summary().serviceName, "unit-service")
  assert.deepEqual(summary().gateways.map(gateway => gateway.id), ["managed"])
  edge.published_models.push({ id: "model-one" })
  assert.deepEqual(summary().gateways.map(gateway => gateway.id), ["managed", "edge"])
  assert.deepEqual(Array.from(harness.render().props.target.gateways, gateway => gateway.id), ["managed"])
  edge.deployment.retired_at = "2026-09-26T00:00:00Z"
  assert.deepEqual(summary().gateways.map(gateway => gateway.id), ["managed"])
  target.deployments[0].published_models = []
  assert.deepEqual(summary().gateways, [])
  assert.equal(harness.render().props.emptyLabel, "网关未记录")
})

test("Connection access keeps unavailable gateway evidence distinct from direct access", () => {
  const props = { runtime: { gateway_profile_id: "first", gateway_name: null }, profiles, models: [], topology: null }
  const harness = componentHarness("ConnectionTargetGatewayCell", props, { code: pageCode })
  assert.equal(harness.render().props.target.apimName, "First")
  assert.deepEqual(harness.render().props.target.gateways, [])
  props.profiles = []
  assert.equal(harness.render().props.target.apimName, "first")
  props.topology = { items: [] }
  assert.deepEqual(harness.render().props.target.gateways, [])
  props.runtime.gateway_profile_id = null
  assert.ok(harness.find(node => node.props?.children === "提供方直连"))
})

test("the page routes apim URLs and preserves source three-tab compatibility for old backends", () => {
  assert.equal(componentHarness("modelManagementTabFromUrl", {}, { code: pageCode }).render(), "apim")
  const harness = componentHarness("ModelWorkspace", {
    registry: { models: [], providers: [], runtimes: [], gateways: [] }, topology: { items: [], total: 0 },
    topologyAvailable: true, tab: "models", publications: [], loadingRuntimeHealthIds: new Set(),
  }, { code: pageCode })
  assert.deepEqual(harness.all().filter(node => node.props?.["data-tab"]).map(node => node.props["data-tab"]), ["models", "connections", "gateways", "apim"])
  harness.props.topologyAvailable = false
  assert.deepEqual(harness.all().filter(node => node.props?.["data-tab"]).map(node => node.props["data-tab"]), ["models", "connections", "gateways"])
})

test("full catalogue readers retain their view without owner mutation controls", () => {
  const registry = {
    models: [{ id: "model", model_key: "unit", display_name: "Unit", runtime_id: "runtime", capabilities: [], enabled: true }],
    runtimes: [{ id: "runtime", name: "Unit runtime", provider_id: "provider", config: {}, enabled: true }],
    providers: [{ id: "provider", name: "Unit", provider_kind: "foundry", enabled: true }],
    gateways: [],
  }
  for (const role of ["owner", "member"]) {
    const view = componentHarness("ModelWorkspace", {
      readOnly: false, registry, topology: null, topologyAvailable: false,
      tab: "models", publications: [],
    }, { code: pageCode, role })
    assert.deepEqual(view.all().filter(node => node.props?.["data-tab"]).map(node => node.props["data-tab"]),
      ["models", "connections", "gateways"])
    assert.equal(view.find(node => node.type?.name === "ModelRow").props.readOnly, false)
    assert.equal(view.find(node => node.type?.name === "ModelRow").props.canManage, role === "owner")
    view.props.tab = "connections"
    assert.equal(view.find(node => node.type?.name === "ConnectionRow").props.canManage, role === "owner")
  }
})

test("model workspace applies filters and search to models, pending rows, empty states and totals", () => {
  const registry = {
    gateways: profiles,
    providers: [{ id: "provider", name: "Foundry", brand_key: "microsoft_foundry", enabled: true }],
    runtimes: [{ id: "connection", name: "Connection", provider_id: "provider", gateway_profile_id: "first", brand_key: "microsoft_foundry", runtime_kind: "foundry", enabled: true, health_status: "unknown", config: {} }],
    models: [
      { id: "alpha", model_key: "gpt-alpha", display_name: "Alpha", runtime_id: "connection", provider_id: "provider", family_key: "openai", capabilities: ["chat"], enabled: true },
      { id: "beta", model_key: "claude-beta", display_name: "Beta", runtime_id: "connection", provider_id: "provider", family_key: "claude", capabilities: ["chat"], enabled: false },
    ],
  }
  const harness = componentHarness("ModelWorkspace", {
    registry, topology: { items: [], total: 0 }, topologyAvailable: true, tab: "models",
    availabilityByModel: new Map(), onOpenAvailability() {},
    publications: [{ id: "pending", model_key: "deepseek-pending", display_name: "DeepSeek pending", publication_kind: "model_add", status: "queued", updated_at: "2026-01-01T00:00:00Z" }],
    loadingRuntimeHealthIds: new Set(),
  }, { code: pageCode })
  const visible = () => harness.all().filter(node => ["ModelRow", "PublicationModelRow"].includes(node.type?.name))
    .map(node => node.props.model?.model_key ?? node.props.publication.model_key)
  const apply = value => harness.find(node => node.type === "ModelInventoryFilterMenu").props.onChange(value)
  const search = value => harness.find(node => node.type === "ExpandableSearch").props.onChange(value)
  assert.deepEqual(visible(), ["gpt-alpha", "claude-beta", "deepseek-pending"])
  apply({ ...modelFilters.emptyModelFilters(), family: ["deepseek"] })
  assert.deepEqual(visible(), ["deepseek-pending"])
  assert.equal(harness.find(node => node.props?.className === "smh-empty"), undefined)
  assert.ok(harness.find(node => node.type === "footer").props.children.includes(1))
  apply({ ...modelFilters.emptyModelFilters(), status: ["enabled"], capability: ["chat"] })
  assert.deepEqual(visible(), ["gpt-alpha"])
  search(" beta ")
  assert.deepEqual(visible(), [])
  assert.ok(harness.find(node => node.props?.className === "smh-empty"))
  assert.ok(harness.find(node => node.type === "footer").props.children.includes(0))
  apply(modelFilters.emptyModelFilters())
  assert.deepEqual(visible(), ["claude-beta"])
  search("")
  assert.deepEqual(visible(), ["gpt-alpha", "claude-beta", "deepseek-pending"])
})

test("model rows separate same-alias publications by APIM and render a dedicated target column", () => {
  const registry = {
    gateways: profiles,
    providers: [{ id: "provider", name: "Foundry", brand_key: "microsoft_foundry", enabled: true }],
    runtimes: [{ id: "connection", name: "Connection", provider_id: "provider", gateway_profile_id: "first", brand_key: "microsoft_foundry", runtime_kind: "foundry", enabled: true, config: {} }],
    models: [{ id: "alpha", model_key: "same-alias", display_name: "Alpha", runtime_id: "connection", provider_id: "provider", capabilities: ["chat"], enabled: true }],
  }
  const publications = [
    { id: "own", gateway_profile_id: "first", model_key: "same-alias", publication_kind: "model_add", status: "active", updated_at: "2026-01-01T00:00:00Z" },
    { id: "other", gateway_profile_id: "second", model_key: "same-alias", display_name: "Another target", publication_kind: "model_add", status: "failed", updated_at: "2026-01-02T00:00:00Z" },
  ]
  const target = topology({ apim_target_id: "first" })
  target.deployments[0].published_models = [{ id: "alpha" }]
  const availability = { model_id: "alpha", status: "pending", desired_enabled: false }
  const opened = []
  const harness = componentHarness("ModelWorkspace", { registry, publications, topology: { items: [target] }, topologyAvailable: true, tab: "models", loadingRuntimeHealthIds: new Set(), availabilityByModel: new Map([["alpha", availability]]), onOpenAvailability: id => opened.push(id) }, { code: pageCode })
  const row = harness.find(node => node.type?.name === "ModelRow")
  assert.equal(row.props.availability, availability)
  assert.equal("onToggle" in row.props, false)
  row.props.onOpenAvailability()
  assert.deepEqual(opened, ["alpha"])
  assert.equal(row.props.publication, null)
  assert.equal(row.props.target.gateways[0].id, "managed")
  assert.equal(harness.find(node => node.type?.name === "PublicationModelRow").props.publication.id, "other")
  const headings = harness.all().filter(node => node.props?.role === "columnheader")
  assert.deepEqual(headings.map(node => node.props["aria-label"]), ["模型", "运行时", "目标网关", "上下文 / 价格", "状态", "操作"])
  const cell = componentHarness("ModelTargetGatewayCell", { target: row.props.target }, { code: pageCode })
  assert.equal(cell.render().props.role, "cell")
  assert.ok(cell.find(node => node.props?.["data-deployment-id"] === "managed"))
  assert.ok(cell.find(node => node.props?.children === "托管网关"))
  const missing = componentHarness("ModelTargetGatewayCell", { target: { gateways: [], apimName: "First", serviceName: null } }, { code: pageCode })
  assert.ok(missing.find(node => node.props?.children === "目标未记录"))
})

test("source initialization queries honor capability presence and active-only 1.5-second polling", () => {
  const props = {
    mode: "apim", registry: { models: [], runtimes: [], gateways: [] },
    topology: { items: [], total: 0, resource_lifecycle_available: true },
    loading: false, error: null, onTabChange() {}, onToggleSidebar() {},
  }
  const harness = componentHarness("ApimGatewayWorkspace", props)
  const query = () => { harness.render(); return harness.queries.find(options => options.queryKey.includes("apim-onboarding")) }
  assert.equal(query().enabled, false)
  props.topology.onboarding_available = false
  assert.equal(query().enabled, true)
  assert.equal(query().refetchInterval({ state: { data: { items: [{ status: "queued" }] } } }), 1500)
  assert.equal(query().refetchInterval({ state: { data: { items: [{ status: "failed" }, { status: "succeeded" }] } } }), false)
  props.mode = "gateways"
  assert.equal(query().enabled, false)
  props.mode = "apim"
  const member = componentHarness("ApimGatewayWorkspace", props, { role: "member" })
  member.render()
  assert.equal(member.queries.find(options => options.queryKey.includes("apim-onboarding")).enabled, false)
})

test("source APIM collapse keeps its children and search preserves the total tab count", () => {
  const target = topology()
  const harness = componentHarness("ApimGatewayWorkspace", {
    mode: "apim", registry: { models: [], runtimes: [], gateways: profiles },
    topology: { items: [target], total: 1, resource_lifecycle_available: true },
    loading: false, error: null, onTabChange() {}, onToggleSidebar() {},
  })
  const table = () => harness.find(node => node.type?.name === "ApimTable")
  table().props.onToggleTarget("first")
  const collapsed = componentHarness("ApimTable", table().props)
  assert.equal(collapsed.find(node => node.props?.id === "apim-gateways-first").props.hidden, true)
  assert.equal(collapsed.all().filter(node => node.type?.name === "GatewayChildRow").length, 1)
  table().props.onToggleTarget("first")
  assert.equal(componentHarness("ApimTable", table().props).find(node => node.props?.id === "apim-gateways-first").props.hidden, false)
  harness.find(node => node.type === "ExpandableSearch").props.onChange("does-not-exist")
  assert.equal(table().props.targets.length, 0)
  assert.equal(table().props.filtered, true)
  assert.equal(harness.find(node => node.props?.["data-tab"] === "apim").props.children[1].props.children, 1)
})

for (const syncAvailable of [false, true]) test(`source attachment refreshes topology and respects inventory sync availability ${syncAvailable}`, async () => {
  const calls = []
  const harness = componentHarness("ApimGatewayWorkspace", {
    mode: "apim", registry: { models: [], runtimes: [], gateways: profiles, self_hosted_gateway_enabled: true },
    topology: { items: [topology()], total: 1, resource_lifecycle_available: true, inventory_sync_available: syncAvailable },
    loading: false, error: null, onTabChange() {}, onToggleSidebar() {},
  }, { api: {
    addSelfHostedGateway: async (targetId, value) => calls.push(["attach", targetId, value]),
    requestApimTargetInventorySync: async targetId => { calls.push(["sync", targetId]); return { operation: { id: "sync-id", status: "queued" } } },
  } })
  const table = () => harness.find(node => node.type?.name === "ApimTable")
  table().props.onToggleTarget("first")
  table().props.onAttach("first")
  const create = harness.find(node => node.type?.name === "SelfHostedGatewayCreateDialog")
  assert.ok(create)
  assert.equal(harness.find(node => node.type?.name === "GatewayEditor"), undefined)
  create.props.onAdopt("first")
  const editor = harness.find(node => node.type?.name === "GatewayEditor")
  editor.props.onSubmit("first", { native_gateway_id: "edge" })
  await harness.settle()
  assert.deepEqual(calls.map(call => call[0]), syncAvailable ? ["attach", "sync"] : ["attach"])
  assert.ok(calls.every(call => call[1] === "first"))
  assert.equal(table().props.collapsedTargetIds.has("first"), false)
  assert.equal(harness.find(node => node.type?.name === "GatewayEditor"), undefined)
  assert.deepEqual(harness.invalidations, [["registry"]])
})

test("source failed connection validation refreshes persisted evidence", async () => {
  const harness = componentHarness("ApimGatewayWorkspace", {
    mode: "gateways", registry: { models: [], runtimes: [], gateways: profiles },
    topology: { items: [topology({ id: "edge", kind: "self_hosted" })], total: 1, resource_lifecycle_available: true },
    loading: false, error: null, onTabChange() {}, onToggleSidebar() {},
  }, { api: { validateSelfHostedGateway: async () => { throw new Error("Probe failed") } } })
  harness.find(node => node.type?.name === "GatewayTable").props.onValidate("edge")
  await harness.settle()
  assert.deepEqual(harness.invalidations, [["registry"]])
  assert.ok(harness.find(node => node.type?.name === "InfrastructureErrorNotice"))
})

test("source association preserves Gateway identity and blocks published or unknown model dependencies", async () => {
  const target = topology({ id: "edge", kind: "self_hosted", hosting_mode: "kubernetes" })
  const destination = topology()
  destination.target.gateway_profile_id = "second"
  destination.configuration_endpoint = "https://second.configuration.example.test"
  const saved = []
  const props = {
    entry: { ...target.deployments[0], target }, targets: [target, destination],
    canChangeAssociation: true, lifecycleAvailable: true, busy: false, error: null,
    onClose() {}, onSubmit: value => saved.push(value),
  }
  const harness = componentHarness("GatewayAssociationEditor", props)
  assert.equal(harness.find(node => node.props?.type === "submit").props.disabled, true)
  harness.find(node => node.type?.name === "TargetSelect").props.onChange("second")
  harness.find(node => node.props?.type === "url").props.onChange({ target: { value: " https://second.example.test/api " } })
  await submitForm(harness)
  assert.equal(saved[0].apim_target_id, "second")
  assert.equal(saved[0].native_gateway_id, target.deployments[0].deployment.native_gateway_id)
  assert.equal(saved[0].display_name, "Managed")
  assert.equal(saved[0].endpoint_url, "https://second.example.test/api")
  assert.equal(saved[0].hosting_mode, "kubernetes")
  for (const entry of [
    { ...props.entry, published_models: [{ id: "model", display_name: "Model", model_key: "model-key" }] },
    { ...props.entry, published_models_available: false },
  ]) {
    const blocked = componentHarness("GatewayAssociationEditor", { ...props, entry })
    assert.equal(blocked.find(node => node.props?.type === "submit"), undefined)
    assert.equal(blocked.find(node => node.type?.name === "TargetSelect").props.disabled, true)
    await submitForm(blocked)
  }
  assert.equal(saved.length, 1)
})

test("source loading and errors cannot appear as an empty successful inventory", () => {
  const props = {
    mode: "apim", registry: { models: [], runtimes: [], gateways: [] }, topology: null,
    loading: true, error: null, onTabChange() {}, onToggleSidebar() {},
  }
  const harness = componentHarness("ApimGatewayWorkspace", props)
  assert.ok(harness.find(node => node.type?.name === "InfrastructureTableLoading"))
  assert.equal(harness.find(node => node.type === "footer"), undefined)
  props.loading = false
  props.error = new Error("Inventory unavailable")
  assert.ok(harness.find(node => node.props?.role === "alert"))
  assert.equal(harness.find(node => node.type?.name === "ApimTable"), undefined)
  assert.equal(harness.find(node => node.type === "footer"), undefined)
  props.error = null
  props.topology = { items: [], total: 0 }
  assert.ok(harness.find(node => node.type?.name === "ApimTable"))
  assert.ok(harness.find(node => node.type === "footer"))
})

test("source Gateway attachment validates endpoints and keeps the selected APIM without a release-gate field", async () => {
  const saved = []
  const harness = componentHarness("GatewayEditor", {
    targets: [topology()], initialTargetId: "first", available: true, busy: false, error: null,
    onClose() {}, onSubmit: (...values) => saved.push(values),
  }, { code: workspaceCode })
  for (const [label, value] of Object.entries({ "网关名称": " Edge ", "APIM 网关 ID": " edge ", "网关端点": "https://edge.example.test/api?" })) {
    harness.field(label).props.onChange({ target: { value } })
  }
  assert.equal(harness.find(node => node.props?.type === "submit").props.disabled, true)
  harness.field("网关端点").props.onChange({ target: { value: "https://edge.example.test/api" } })
  assert.equal(harness.find(node => node.type?.name === "TargetSelect").props.disabled, true)
  assert.equal(harness.find(node => node.props?.name === "release_gate"), undefined)
  await submitForm(harness)
  assert.equal(saved[0][0], "first")
  assert.equal(saved[0][1].display_name, "Edge")
  assert.equal(saved[0][1].hosting_mode, "kubernetes")
  assert.equal(saved[0][1].release_gate, "required")
  harness.props.available = false
  assert.equal(harness.find(node => node.props?.type === "submit").props.disabled, true)
})

test("source APIM adoption form validates identity without requesting a management credential", async () => {
  const saved = []
  const harness = componentHarness("ApimEditor", { busy: false, error: null, onClose() {}, onSubmit: value => saved.push(value) }, { code: workspaceCode })
  const subscription = "00000000-0000-0000-0000-000000000002"
  const values = { name: " Unit ", tenant_id: "00000000-0000-0000-0000-000000000003", subscription_id: subscription,
    resource_group: "unit", service_name: "unit-service", api_id: "unit-api", gateway_endpoint: "https://unit.example.test/api",
    management_endpoint: `https://management.azure.com/subscriptions/${subscription}/resourceGroups/unit/providers/Microsoft.ApiManagement/service/unit-service`,
  }
  const fieldLabels = { name: "实例名称", tenant_id: "租户 ID", subscription_id: "订阅 ID", resource_group: "资源组", service_name: "APIM 服务名称", api_id: "API ID", gateway_endpoint: "网关端点", management_endpoint: "管理端点" }
  for (const [name, value] of Object.entries(values)) harness.field(fieldLabels[name]).props.onChange({ target: { value } })
  harness.field("仪表板订阅").props.onChange({ target: { value: "unit-dashboard" } })
  harness.field("探测订阅").props.onChange({ target: { value: "unit-probe" } })
  assert.equal(harness.find(node => node.props?.type === "submit").props.disabled, false)
  assert.equal(harness.find(node => node.props?.type === "password"), undefined)
  await submitForm(harness)
  assert.equal(saved[0].name, "Unit")
  assert.equal(saved[0].management_auth_profile_ref, "system_managed_identity")
  harness.field("APIM 服务名称").props.onChange({ target: { value: "other" } })
  assert.equal(harness.find(node => node.props?.type === "submit").props.disabled, true)
})

test("source name editor submits only a trimmed name and honors backend support", async () => {
  const saved = []
  const harness = componentHarness("InfrastructureNameEditor", {
    kind: "gateway", identity: "edge", name: "Edge", supported: true, busy: false, error: null, onClose() {}, onSubmit: value => saved.push(value),
  }, { code: workspaceCode })
  assert.equal(harness.all().filter(node => node.type === "Input").length, 1)
  harness.find(node => node.type === "Input").props.onChange({ target: { value: " Renamed " } })
  await submitForm(harness)
  assert.deepEqual(saved, ["Renamed"])
  harness.props.supported = false
  assert.equal(harness.find(node => node.props?.type === "submit").props.disabled, true)
})

test("source removal confirmation blocks loading or dependencies and retains the shared footer", () => {
  const harness = componentHarness("RemovalDialog", { target: { kind: "apim", id: "first", name: "First" }, preview: null,
    loading: true, busy: false, error: null, onClose() {}, onConfirm() {},
  }, { code: workspaceCode })
  const action = () => harness.find(node => node.type === "AlertDialogAction")
  assert.equal(action().props.disabled, true)
  assert.equal(harness.find(node => node.type === "AlertDialogFooter").props.className, "model-delete-footer")
  harness.props.loading = false
  harness.props.preview = { removal_allowed: false, blockers: ["Remove model connections first"], models: [] }
  assert.equal(action().props.disabled, true)
  harness.props.preview.removal_allowed = true
  assert.equal(action().props.disabled, false)
})

test("source Gateway actions are Owner-only and Managed children have no lifecycle controls", () => {
  const props = { name: "Edge", checkLabel: "验证连接", removeLabel: "移除", busy: false, checking: false, checkDisabled: false, removeDisabled: false,
    onCheck() {}, onEdit() {}, onBinding() {}, onRemove() {},
  }
  const member = componentHarness("InfrastructureActions", props, { code: workspaceCode, role: "member" })
  assert.equal(member.all().filter(node => node.type === "DropdownMenuItem").length, 0)
  const owner = componentHarness("InfrastructureActions", props, { code: workspaceCode })
  assert.equal(owner.render().props.className, "model-row-actions infrastructure-row-actions gateway-name-actions")
  assert.equal(owner.all().filter(node => node.type === "DropdownMenuItem").length, 4)
  const target = topology()
  const child = componentHarness("GatewayChildRow", { entry: { ...target.deployments[0], target }, busy: false, lifecycleAvailable: true }, { code: workspaceCode })
  assert.equal(child.find(node => node.type?.name === "InfrastructureActions"), undefined)
  assert.ok(child.find(node => node.type === "ManagedGatewayLogo"))
})

test("source Gateway validation dispatches directly from the existing Owner action", async () => {
  const calls = []
  const target = topology()
  const harness = componentHarness("ApimGatewayWorkspace", { mode: "gateways", registry: { gateways: profiles, runtimes: [], models: [] },
    topology: { items: [target], total: 1, resource_lifecycle_available: true }, loading: false, error: null,
    onTabChange() {}, onToggleSidebar() {},
  }, { code: workspaceCode, api: { async validateSelfHostedGateway(...values) { calls.push(values) } } })
  harness.find(node => node.type?.name === "GatewayTable").props.onValidate("edge")
  await harness.settle()
  assert.equal(calls.length, 1)
  assert.equal(calls[0][0], "edge")
  assert.ok(calls[0][1].client)
  assert.equal(harness.find(node => node.type === "ManagementCredentialDialog"), undefined)
})

test("source loading state preserves the APIM parent and child hierarchy", () => {
  const apim = componentHarness("InfrastructureTableLoading", { mode: "apim" }, { code: workspaceCode })
  assert.ok(apim.find(node => node.props?.role === "rowgroup" && node.props?.["aria-busy"] === "true"))
  assert.equal(apim.all().filter(node => node.props?.role === "row").length, 2)
  const gateways = componentHarness("InfrastructureTableLoading", { mode: "gateways" }, { code: workspaceCode })
  assert.equal(gateways.all().filter(node => node.props?.role === "row").length, 1)
})

test("source mobile actions remain visible and initialization retry retains its dimensions", () => {
  const { parse } = frontendRequire("postcss")
  const css = parse(readFileSync(new URL("../../../frontend/src/styles/model-platform.css", import.meta.url), "utf8"))
  const mobileRules = []
  const retry = new Map()
  css.walkRules(rule => {
    if (rule.parent.type === "atrule" && rule.parent.params === "(max-width: 760px)") mobileRules.push(rule)
    if (rule.selector === ".apim-onboarding-details .apim-onboarding-error > button.apim-onboarding-retry") {
      rule.walkDecls(declaration => retry.set(declaration.prop, declaration.value))
    }
  })
  assert.ok(mobileRules.some(rule => rule.selector === ".model-row-actions:not(.infrastructure-row-actions) > button:not(.toggle)"))
  assert.ok(!mobileRules.some(rule => rule.selector === ".model-row-actions > button:not(.toggle)"))
  const tabs = mobileRules.find(rule => rule.selector === ".model-workspace .model-tabs")
  assert.equal(tabs.nodes.find(declaration => declaration.prop === "width").value, "100%")
  assert.equal(tabs.nodes.find(declaration => declaration.prop === "overflow-x").value, "auto")
  assert.equal(retry.get("width"), "auto")
  assert.equal(retry.get("height"), "28px")
  assert.equal(retry.get("max-width"), "100%")
})

test("Gateway creation rows share existing item margins without shifting columns", () => {
  const { parse } = frontendRequire("postcss")
  const css = parse(readFileSync(new URL("../../../frontend/src/styles/model-platform.css", import.meta.url), "utf8"))
  const declarationsFor = (selector, mobile = false) => {
    const declarations = new Map()
    css.walkRules(rule => {
      const isMobile = rule.parent.type === "atrule" && rule.parent.params === "(max-width: 760px)"
      if (isMobile === mobile && rule.selectors.includes(selector)) rule.walkDecls(declaration => declarations.set(declaration.prop, declaration.value))
    })
    return declarations
  }
  for (const mobile of [false, true]) {
    assert.deepEqual(declarationsFor(".gateway-provision-item", mobile), declarationsFor(".apim-onboarding-row", mobile))
    assert.deepEqual(declarationsFor(".gateway-provision-item::before", mobile), declarationsFor(".apim-onboarding-row::before", mobile))
    assert.deepEqual(declarationsFor('.gateway-provision-details > [role="cell"]', mobile), declarationsFor('.apim-onboarding-details > [role="cell"]', mobile))
    const row = declarationsFor(".gateway-provision-item .gateway-provision-row", mobile)
    for (const property of ["padding", "padding-inline", "padding-left", "padding-right", "margin", "margin-inline", "grid-template-columns", "width"]) assert.equal(row.has(property), false, property)
  }
  assert.equal(declarationsFor(".gateway-provision-item::before").get("position"), "absolute")
  assert.equal(declarationsFor(".gateway-provision-item::before").get("inset"), "0 16px")
  assert.equal(declarationsFor(".gateway-provision-item::before", true).get("inset-inline"), "12px")
})

for (const [changes, label] of [
  [{ retired_at: "2026-09-23T00:00:00Z" }, "已退役"],
  [{ declared_state: "absent" }, "未发现"],
  [{ endpoint_url: null }, "未配置"],
  [{ declared_state: "unknown" }, "待同步"],
  [{ last_probe_at: null }, "待验证"],
  [{ reachability_state: "unreachable" }, "不可达"],
  [{}, "已验证"],
]) test(`Gateway evidence: ${label}`, () => {
  const target = topology(changes)
  assert.equal(gatewayEvidence({ ...target.deployments[0], target }).label, label)
})

test("declared self-hosted Gateway without API membership is not verified", () => {
  const target = topology({ kind: "self_hosted" })
  const entry = { ...target.deployments[0], inventory: { associated_api_ids: ["other-api"] }, target }
  assert.equal(gatewayEvidence(entry).label, "未关联")
  assert.equal(apimGatewayEntries(topology({ retired_at: "2026-09-23T00:00:00Z" })).length, 0)
})

test("legacy profiles remain selectable only in compatibility mode", () => {
  assert.equal(gatewayPublicationChoices(profiles, null, false)[0].targetId, "first")
  assert.deepEqual(gatewayPublicationChoices(profiles, null, true), [])
})

test("required sibling readiness gates selected optional deployments", () => {
  const target = topology({ reachability_state: "unknown" })
  target.deployments.push(topology({ id: "optional", kind: "self_hosted", release_gate: "optional" }).deployments[0])
  const choices = gatewayPublicationChoices(profiles, { items: [target] }, true)
  assert.equal(choices.length, 2)
  assert.ok(choices.every(choice => !choice.selectable && choice.reason === "Required Gateway 未就绪"))
  target.target.drift_state = "drifted"
  assert.ok(gatewayPublicationChoices(profiles, { items: [target] }, true).every(choice => !choice.selectable))
})

test("an explicit invalid selection never jumps to another APIM or deployment", () => {
  const choices = gatewayPublicationChoices(profiles, { items: [topology()] }, true)
  assert.equal(resolveGatewaySelection(profiles, choices, { targetId: "missing", deploymentId: null }).choice, undefined)
  assert.equal(resolveGatewaySelection(profiles, choices, { targetId: "first", deploymentId: "removed" }).choice, undefined)
  assert.equal(resolveGatewaySelection(profiles, choices, { targetId: null, deploymentId: null }).choice.deploymentId, "managed")
})

test("topology clients preserve missing, authorization and service failures", async () => {
  for (const status of [401, 403, 404, 500, 503]) {
    await assert.rejects(apiHarness(async () => { throw new ApiError(status) }).apimTargetTopologies(), error => error.status === status)
  }
})

test("initialization clients use exact URLs and preserve authorization errors", async () => {
  for (const status of [401, 403, 404, 500, 503]) {
    await assert.rejects(apiHarness(async () => { throw new ApiError(status) }).apimOnboardingOperations(), error => error.status === status)
  }
  const calls = []
  const api = apiHarness(async (...args) => { calls.push(args); return {} })
  const request = { tenant_id: "unit-tenant", resource_id: "unit-resource" }
  const start = { request, confirmation_sha256: "a".repeat(64) }
  await api.previewApimOnboarding(request)
  await api.startApimOnboarding(start)
  await api.retryApimOnboarding("first/second")
  assert.equal(calls[0][0], "/api/v1/model-management/apim-onboarding/preview")
  assert.equal(calls[0][1], request)
  assert.equal(calls[1][0], "/api/v1/model-management/apim-onboarding")
  assert.equal(calls[1][1], start)
  assert.equal(calls[2][0], "/api/v1/model-management/apim-onboarding/first%2Fsecond/retry")
  assert.equal(calls[2][1].method, "POST")
})

test("source management clients use Owner session without extra credential parameters", async () => {
  const calls = []
  const api = apiHarness(async (...args) => { calls.push(args); return {} })
  const target = { name: "Unit APIM" }
  const preview = { tenant_id: "unit-tenant", resource_id: "unit-resource" }
  const start = { request: preview, confirmation_sha256: "a".repeat(64) }
  await api.addApimTarget(target)
  await api.previewApimOnboarding(preview)
  await api.startApimOnboarding(start)
  await api.retryApimOnboarding("first/second")
  await api.validateSelfHostedGateway("first/second")
  assert.equal(calls.length, 5)
  for (const [path, init] of calls) {
    assert.ok(path.startsWith("/api/v1/model-management/"))
    assert.equal(init.headers?.Authorization, undefined)
  }
  assert.equal(calls[0][1], target)
  assert.equal(calls[1][1], preview)
  assert.equal(calls[2][1], start)
  assert.equal(calls[3][1].method, "POST")
  assert.equal(Object.keys(calls[4][1]).length, 0)
  assert.equal(calls[3][1].body, undefined)
  assert.equal(calls[4][1].body, undefined)
  assert.ok(calls[3][0].includes("first%2Fsecond"))
  assert.ok(calls[4][0].includes("first%2Fsecond"))
})

test("initialization polls only active tasks and preserves accepted retry identity", async () => {
  const accepted = { id: "new", gateway_profile_id: "first", status: "queued" }
  const harness = componentHarness("ApimGatewayWorkspace", { mode: "apim", registry: { models: [], runtimes: [], gateways: profiles },
    topology: { items: [topology()], onboarding_available: true }, loading: false }, { api: {
    retryApimOnboarding: async () => ({ operation: accepted }),
  } })
  harness.render()
  const options = harness.queries.find(query => query.queryKey.includes("apim-onboarding"))
  for (const status of ["succeeded", "failed", "restored"]) {
    assert.equal(options.refetchInterval({ state: { data: { items: [{ status }] } } }), false)
  }
  assert.equal(options.refetchInterval({ state: { data: { items: [{ status: "queued" }] } } }), 1500)
  assert.equal(options.retry, false)
  harness.find(node => node.type?.name === "ApimTable").props.onRetry("old")
  await harness.settle()
  assert.deepEqual(harness.queryWrites[0], [["operation", "new"], accepted])
})

function initializationPlan(ready = true) {
  return {
    request: { tenant_id: "00000000-0000-0000-0000-000000000012", resource_id: "/subscriptions/00000000-0000-0000-0000-000000000034/resourceGroups/unit/providers/Microsoft.ApiManagement/service/unit-service", name: "Unit APIM" },
    service_name: "unit-service", service_tier: "Developer", location: "unit-region",
    managed_gateway_origin: "https://unit-service.azure-api.net/", api_path: "turnstile/unit", api_id: "unit-api",
    dashboard_subscription_id: "unit-dashboard", probe_subscription_id: "unit-probe",
    initial_monthly_token_limit: 100000, initial_tokens_per_minute: 100000,
    steps: ["validate_target", "create_api"], blockers: ready ? [] : ["budget_execution_not_ready"],
    ready, confirmation_sha256: "a".repeat(64),
  }
}
function onboardingHarness(api, extra = {}) {
  const harness = componentHarness("ApimOnboardingDialog", {
    available: true, onClose() {}, onAccepted() {}, onSettled() {}, ...extra,
  }, { code: onboardingCode, api })
  for (const [index, input] of harness.all().filter(node => node.type === "Input").entries()) {
    input.props.onChange({ target: { value: ` ${initializationPlan().request[["name", "tenant_id", "resource_id"][index]]} ` } })
  }
  return harness
}
const submitForm = async harness => {
  harness.find(node => node.type === "form").props.onSubmit({ preventDefault() {} })
  await new Promise(resolve => setImmediate(resolve))
}

test("new Gateway dialog requires no native ID and retries an uncertain submission with identical identity", async () => {
  const calls = []
  const accepted = []
  const harness = componentHarness("SelfHostedGatewayCreateDialog", {
    targets: [topology()], initialTargetId: null, available: true,
    onClose() {}, onAdopt() {}, onAccepted: value => accepted.push(value), onSettled() {},
  }, { code: creationCode, api: { createSelfHostedGateway: async (...args) => {
    calls.push(args)
    if (calls.length === 1) throw new Error("Response lost")
    return { operation: { id: "created" } }
  } } })
  assert.equal(harness.find(node => node.props?.name === "native_gateway_id"), undefined)
  assert.equal(harness.find(node => node.type === "form").props["data-request-id"], undefined)
  for (const [name, value] of Object.entries({ display_name: "  Docker edge  ", endpoint_url: "https://edge.test/unit/llm" })) {
    harness.find(node => node.props?.name === name).props.onChange({ target: { value } })
  }
  assert.equal(harness.find(node => node.props?.type === "submit").props.disabled, true)
  harness.find(node => node.type === "Checkbox").props.onCheckedChange(true)
  await submitForm(harness)
  assert.equal(harness.find(node => node.props?.role === "alert").props.children, "Response lost")
  assert.ok(harness.all().filter(node => node.type === "Input").every(node => node.props.disabled))
  await submitForm(harness)
  assert.equal(calls.length, 2)
  assert.deepEqual(calls[0], calls[1])
  assert.equal(calls[0][2], "unit-request-id")
  assert.equal(calls[0][1].display_name, "Docker edge")
  assert.equal(calls[0][1].hosting_mode, "docker")
  assert.equal("native_gateway_id" in calls[0][1], false)
  assert.equal(accepted[0].id, "created")
})

test("new Gateway creation capability fails closed and old association stays a separate action", async () => {
  let adopted = false
  const harness = componentHarness("SelfHostedGatewayCreateDialog", {
    targets: [topology()], initialTargetId: "first", available: false,
    onClose() {}, onAdopt: () => { adopted = true }, onAccepted() {}, onSettled() {},
  }, { code: creationCode })
  assert.equal(harness.find(node => node.props?.type === "submit").props.disabled, true)
  assert.ok(harness.find(node => node.props?.role === "status"))
  harness.find(node => node.type === "Button" && node.props.children?.includes?.("关联已有网关")).props.onClick()
  assert.equal(adopted, true)
})

test("startup configuration stays outside query state and DOM, downloads then clears on close", async () => {
  const blobs = []
  const links = []
  const revoked = []
  const native = `turnstile-${"a".repeat(32)}`
  const environment = `config.service.auth=GatewayKey ${native}&confidential-bootstrap-token\n`
  let requestedSignal
  class BootstrapURL extends URL {
    static createObjectURL(blob) { blobs.push(blob); return "blob:unit" }
    static revokeObjectURL(url) { revoked.push(url) }
  }
  const harness = componentHarness("SelfHostedGatewayBootstrapDialog", {
    deploymentId: "edge", name: "Docker edge", onClose() {}, onValidate() {},
  }, { code: creationCode, api: { requestGatewayBootstrap: async (id, value, signal) => {
    assert.equal(id, "edge"); assert.equal(value.expires_in_hours, 1); assert.equal(value.endpoint_control_confirmed, true); requestedSignal = signal
    return { native_gateway_id: native, deployment_id: id,
      configuration_endpoint: "https://unit.configuration.azure-api.net", expires_at: new Date(Date.now() + 3600000).toISOString(),
      image: "mcr.microsoft.com/azure-api-management/gateway:2.12.1", environment_file_name: `${native}.env`,
      environment_file: environment, docker_command: `docker run --env-file ./${native}.env`, renewal_command: `docker stop ${native}` }
  } }, globals: {
    URL: BootstrapURL,
    document: { createElement: () => ({ click() { links.push(this) }, removeAttribute() {}, remove() {} }) },
  } })
  harness.render()
  const cleanup = harness.effects[0]()
  assert.equal(harness.mutationVariables.length, 0)
  assert.equal(harness.queries.length, 0)
  const issue = () => harness.find(node => node.type === "Button" && node.props.children?.includes?.("签发并下载配置"))
  assert.equal(issue().props.disabled, true)
  issue().props.onClick()
  assert.equal(requestedSignal, undefined)
  harness.find(node => node.type === "Checkbox").props.onCheckedChange(true)
  issue().props.onClick()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(requestedSignal.aborted, false)
  assert.equal(JSON.stringify(harness.render()).includes("confidential-bootstrap-token"), false)
  assert.ok(harness.find(node => node.type === "pre" && node.props.children === `docker stop ${native}`))
  assert.equal(await blobs[0].text(), environment)
  assert.equal(links[0].download, `${native}.env`)
  assert.deepEqual(revoked, ["blob:unit"])
  cleanup()
  assert.equal(blobs.length, 1)
})

test("newly created configuration is waiting for its container, never reported verified", () => {
  const target = topology({ id: "edge", native_gateway_id: "edge", kind: "self_hosted", provisioning_operation_id: "creation", last_probe_at: null, reachability_state: "unknown" })
  const evidence = gatewayEvidence(apimGatewayEntries(target)[0])
  assert.equal(evidence.state, "warning")
  assert.equal(evidence.label, "待启动")
})

test("initialization uses the confirmed server plan and invalidates it on Back", async () => {
  const plan = initializationPlan()
  const calls = []
  const accepted = []
  const harness = onboardingHarness({
    previewApimOnboarding: async request => { calls.push(["preview", request]); return plan },
    startApimOnboarding: async request => { calls.push(["start", request]); return { operation: { id: "unit-operation" } } },
  }, { onAccepted: operation => accepted.push(operation) })
  await submitForm(harness)
  assert.equal(calls[0][1].name, "Unit APIM")
  assert.equal(calls[0][1].tenant_id, plan.request.tenant_id)
  assert.equal(harness.all().filter(node => node.type === "Input").length, 0)
  await submitForm(harness)
  assert.equal(calls[1][1].request, plan.request)
  assert.equal(calls[1][1].confirmation_sha256, plan.confirmation_sha256)
  assert.equal(accepted[0].id, "unit-operation")
  harness.find(node => node.type === "Button" && node.props.children?.includes?.("返回修改")).props.onClick()
  assert.equal(harness.all().find(node => node.type === "Input").props.value.trim(), "Unit APIM")
  await submitForm(harness)
  assert.equal(calls[2][0], "preview")
})

test("blocked initialization plans can recheck but never start", async () => {
  let checks = 0
  const harness = onboardingHarness({
    previewApimOnboarding: async () => { checks++; return initializationPlan(false) },
    startApimOnboarding: async () => { throw new Error("blocked plan must not start") },
  })
  await submitForm(harness)
  assert.ok(harness.find(node => node.props?.role === "alert"))
  await submitForm(harness)
  assert.equal(checks, 2)
})

test("initialization follows the source Owner flow without a management credential field", async () => {
  const calls = []
  const harness = onboardingHarness({
    previewApimOnboarding: async (value, context) => { calls.push({ value, context }); return initializationPlan() },
    startApimOnboarding: async (value, context) => { calls.push({ value, context }); return { operation: { id: "unit-operation" } } },
  })
  assert.equal(harness.find(node => node.type === "ManagementCredentialField"), undefined)
  await submitForm(harness)
  await submitForm(harness)
  assert.equal(calls.length, 2)
  assert.ok(calls.every(call => call.context.client && !call.context.headers))
})

test("initialization prevents duplicate submission and dismissal until preview settles", async () => {
  let finish
  let calls = 0
  let closes = 0
  const harness = onboardingHarness({ previewApimOnboarding: () => { calls++; return new Promise(resolve => { finish = resolve }) } }, { onClose() { closes++ } })
  const pending = submitForm(harness)
  await submitForm(harness)
  harness.render().props.onOpenChange(false)
  assert.equal(calls, 1)
  assert.equal(closes, 0)
  assert.ok(harness.all().filter(node => node.type === "Input").every(node => node.props.disabled))
  finish(initializationPlan())
  await pending
  await harness.settle()
  harness.render().props.onOpenChange(false)
  assert.equal(closes, 1)
})

test("initialization error preserves the confirmed plan and disables unavailable execution", async () => {
  const harness = onboardingHarness({
    previewApimOnboarding: async () => initializationPlan(),
    startApimOnboarding: async () => { throw new Error("Preflight unavailable") },
  })
  await submitForm(harness)
  await submitForm(harness)
  assert.equal(harness.find(node => node.props?.role === "alert").props.children, "Preflight unavailable")
  assert.ok(harness.find(node => node.props?.["aria-label"] === "APIM 初始化计划"))
  harness.props.available = false
  assert.equal(harness.find(node => node.props?.type === "submit").props.disabled, true)
})

test("initialization progress retains failure, exact retry identity and completed steps", async () => {
  const retries = []
  const operation = { id: "failed-task", semantic_preview: initializationPlan(), status: "failed", worker_available: true,
    checkpoint: { completed_steps: ["validate_target", "create_api"], retry_of: "previous-task" }, error_message: "Permission preflight failed" }
  const harness = componentHarness("ApimOnboardingRow", { operation, available: true, retryingId: null, onRetry: id => { retries.push(id) } }, { code: onboardingCode })
  assert.equal(harness.all().filter(node => node.props?.["data-complete"] === true).length, 2)
  harness.find(node => node.props?.className === "apim-onboarding-retry").props.onClick()
  assert.deepEqual(retries, ["failed-task"])
  harness.find(node => node.props?.["aria-label"] === "收起初始化进度").props.onClick()
  assert.equal(harness.find(node => node.props?.role === "alert").props.children, "Permission preflight failed")
  harness.props.retryingId = "another-task"
  assert.equal(harness.find(node => node.props?.className === "apim-onboarding-retry").props.disabled, true)
})

test("Self-hosted clients keep exact identity, minimal name payload and mutation methods", async () => {
  const calls = []
  const api = apiHarness(async (...args) => { calls.push(args); return {} })
  const payload = { native_gateway_id: "edge", display_name: "Edge", endpoint_url: "https://edge.example.test" }
  await api.addSelfHostedGateway("target/path", payload)
  await api.renameSelfHostedGateway("edge/path", "Renamed")
  await api.validateSelfHostedGateway("edge/path")
  await api.previewSelfHostedGatewayRemoval("edge/path")
  await api.removeSelfHostedGateway("edge/path")
  const change = { ...payload, apim_target_id: "destination" }
  await api.changeSelfHostedGatewayAssociation("edge/path", change)
  const root = "/api/v1/model-management/self-hosted-gateways/edge%2Fpath"
  assert.equal(calls[0][0], "/api/v1/model-management/apim-targets/target%2Fpath/self-hosted-gateways")
  assert.equal(calls[0][1], payload)
  assert.deepEqual(JSON.parse(calls[1][1].body), { display_name: "Renamed" })
  assert.equal(calls[1][1].method, "PATCH")
  assert.deepEqual(calls.slice(1).map(call => call[0]), [root + "/name", root + "/validations", root + "/removal-preview", root, root + "/apim-association"])
  assert.equal(Object.keys(calls[2][1]).length, 0)
  assert.equal(calls[4][1].method, "DELETE")
  assert.equal(calls[5][1], change)
  assert.equal(calls[5][2], "PUT")
})

test("confirmed Self-hosted names and retirements survive stale topology responses", async () => {
  const { finopsKeys, storeRegistry, storeGatewayDeploymentName } = queryHarness()
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const previous = { apim_target_topology: { items: [topology({ id: "edge", apim_target_id: "first", kind: "self_hosted", display_name: "Old" })] } }
  client.setQueryData(finopsKeys.registry, previous)
  let release
  const pending = client.fetchQuery({ queryKey: finopsKeys.registry, queryFn: () => new Promise(resolve => { release = resolve }) }).catch(() => {})
  await storeGatewayDeploymentName(client, "edge", " Confirmed ")
  release(previous)
  await pending
  assert.equal(client.getQueryData(finopsKeys.registry).apim_target_topology.items[0].deployments[0].deployment.display_name, "Confirmed")
  await storeRegistry(client, { apim_target_topology: { items: [{ ...previous.apim_target_topology.items[0], deployments: [], self_hosted_gateway_count: 0 }] } })
  assert.equal(client.getQueryData(finopsKeys.registry).apim_target_topology.items[0].deployments.length, 0)
  assert.equal(client.getQueryData(finopsKeys.registry).apim_target_topology.items[0].self_hosted_gateway_count, 0)
  client.clear()
})

test("confirmed reassociation removes the old entry and adds only its exact destination", async () => {
  const { finopsKeys, storeRegistry } = queryHarness()
  const client = new QueryClient()
  const first = topology({ id: "old-edge", apim_target_id: "first", kind: "self_hosted" })
  const second = { ...topology(), target: { ...topology().target, gateway_profile_id: "second" }, deployments: [] }
  client.setQueryData(finopsKeys.registry, { apim_target_topology: { items: [first, second] } })
  const saved = { ...first.deployments[0], deployment: { ...first.deployments[0].deployment, id: "new-edge", apim_target_id: "second" } }
  await storeRegistry(client, { apim_target_topology: { items: [{ ...first, deployments: [] }, { ...second, deployments: [saved], self_hosted_gateway_count: 1 }] } })
  const items = client.getQueryData(finopsKeys.registry).apim_target_topology.items
  assert.equal(items[0].deployments.length, 0)
  assert.equal(items[1].deployments[0].deployment.id, "new-edge")
  assert.equal(items[1].self_hosted_gateway_count, 1)
  client.clear()
})

function selfHostedEntry() {
  const target = topology({ id: "edge", apim_target_id: "first", kind: "self_hosted", native_gateway_id: "edge", hosting_mode: "docker", display_name: "Edge", location: "Unit" })
  return { ...target.deployments[0], target }
}

test("multi-target clients preserve parent and child identity with exact public URLs", async () => {
  const calls = []
  const rollout = { id: "parent", status: "partial", logical_model_id: "logical-model", children: [
    { apim_target_id: "first", publication_id: "child-one", required: true, status: "succeeded" },
    { apim_target_id: "second", publication_id: "child-two", required: false, status: "failed" },
  ] }
  const response = { rollout, status_url: "/api/v1/model-management/rollouts/parent", publications: [
    { id: "child-one", gateway_profile_id: "first", status: "active" },
    { id: "child-two", gateway_profile_id: "second", status: "failed", retry_requires_credential: true },
  ] }
  const api = apiHarness(async (...args) => { calls.push(args); return args[0].endsWith("?limit=50") ? { items: [rollout] } : rollout },
    async (...args) => { calls.push(args); return response })
  const payload = { children: [{ publication: { gateway_profile_id: "first" } }, { publication: { gateway_profile_id: "second" }, required: false }] }
  const accepted = await api.publishMultiTargetModel(payload)
  assert.equal(calls[0][0], "/api/v1/model-management/rollouts")
  assert.equal(calls[0][1], payload)
  assert.equal(accepted.rollout, rollout)
  assert.equal(accepted.status_url, response.status_url)
  assert.deepEqual(Array.from(accepted.publications, item => item.id), ["child-one", "child-two"])
  assert.equal(accepted.publications[1].retry_requires_credential, true)
  assert.equal((await api.multiTargetRollouts()).items[0], rollout)
  assert.equal(await api.multiTargetRollout("parent/path"), rollout)
  assert.equal(calls[1][0], "/api/v1/model-management/rollouts?limit=50")
  assert.equal(calls[2][0], "/api/v1/model-management/rollouts/parent%2Fpath")
})

test("multi-target clients never turn authorization or availability errors into success", async () => {
  for (const status of [401, 403, 404, 409, 503]) {
    const api = apiHarness(async () => { throw new ApiError(status) })
    await assert.rejects(api.publishMultiTargetModel({ children: [] }), error => error.status === status)
    await assert.rejects(api.multiTargetRollout("parent"), error => error.status === status)
    await assert.rejects(api.multiTargetRollouts(), error => error.status === status)
  }
})

test("registration and sync clients use the exact public routes", async () => {
  const calls = []
  const api = apiHarness(async (...args) => { calls.push(args); return { operation: { id: "queued" } } })
  const payload = { name: "Unit", tenant_id: "unit-tenant", api_id: "unit-api" }
  await api.addApimTarget(payload)
  await api.requestApimTargetInventorySync("first/second")
  assert.equal(calls[0][0], "/api/v1/model-management/apim-targets")
  assert.equal(calls[0][1], payload)
  assert.equal(calls[1][0], "/api/v1/model-management/apim-targets/first%2Fsecond/inventory-syncs")
  assert.equal(calls[1][1].method, "POST")
})

test("a late topology read cannot replace a confirmed target write", async () => {
  const { finopsKeys, storeRegistry } = queryHarness()
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const previous = { apim_target_topology: { items: [topology()], total: 1, inventory_sync_available: true } }
  client.setQueryData(finopsKeys.registry, previous)
  let release
  const pending = client.fetchQuery({ queryKey: finopsKeys.registry, queryFn: () => new Promise(resolve => { release = resolve }) }).catch(() => {})
  const saved = topology()
  saved.target.service_name = "confirmed-service"
  await storeRegistry(client, { apim_target_topology: { ...previous.apim_target_topology, items: [saved] } })
  release(previous)
  await pending
  assert.equal(client.getQueryData(finopsKeys.registry).apim_target_topology.items[0].target.service_name, "confirmed-service")
  assert.equal(client.getQueryData(finopsKeys.registry).apim_target_topology.total, 1)
  client.clear()
})
