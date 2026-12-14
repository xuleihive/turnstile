import assert from "node:assert/strict"
import { createRequire } from "node:module"
import test from "node:test"
import { fileURLToPath } from "node:url"
import { runInNewContext } from "node:vm"

import { availabilityPresentation, availabilityRefetchInterval } from "../../../frontend/src/lib/model-availability.ts"
import { personMayInvoke, resolveInvocationModel } from "../../../frontend/src/lib/gateway-topology.ts"
import * as runtimeHealth from "../../../frontend/src/lib/runtime-health.ts"
import * as assistantSettings from "../../../frontend/src/components/assistant/settings-update.ts"

const frontendRequire = createRequire(new URL("../../../frontend/package.json", import.meta.url))
const { rolldown } = await import(frontendRequire.resolve("rolldown"))
const entry = fileURLToPath(new URL("../../../frontend/src/components/model-management/model-availability.tsx", import.meta.url))
const bundle = await rolldown({ input: entry, external: path => path !== entry, transform: { jsx: { runtime: "automatic" } }, treeshake: false })
let component
try { component = (await bundle.generate({ format: "cjs" })).output[0].code }
finally { await bundle.close() }

const settingsEntry = fileURLToPath(new URL("../../../frontend/src/pages/settings-page.tsx", import.meta.url))
const settingsBundle = await rolldown({ input: settingsEntry, external: path => path !== settingsEntry,
  transform: { jsx: { runtime: "automatic" } }, treeshake: false,
  plugins: [{ name: "settings-test-export", transform(source, id) { return id === settingsEntry ? `${source}\nexport { AssistantSection, useAssistantEditor }` : null } }],
})
let settingsComponent
try { settingsComponent = (await settingsBundle.generate({ format: "cjs" })).output[0].code }
finally { await settingsBundle.close() }

const menuEntry = fileURLToPath(new URL("../../../frontend/src/lib/menu-access.ts", import.meta.url))
const menuBundle = await rolldown({ input: menuEntry, external: path => path !== menuEntry, treeshake: false })
const menuAccess = {}
try {
  const code = (await menuBundle.generate({ format: "cjs" })).output[0].code
  runInNewContext(code, { exports: menuAccess, require: () => ({ canDownloadPlugin: () => false }) })
} finally { await menuBundle.close() }

const queriesEntry = fileURLToPath(new URL("../../../frontend/src/data-sources/apim/queries.ts", import.meta.url))
const queriesBundle = await rolldown({ input: queriesEntry, external: path => path !== queriesEntry, treeshake: false })
let queriesComponent
try { queriesComponent = (await queriesBundle.generate({ format: "cjs" })).output[0].code }
finally { await queriesBundle.close() }

class ApiError extends Error {
  constructor(status) { super(`HTTP ${status}`); this.status = status }
}

function componentHarness(initial = readback(), send = async (_modelId, value) => ({
  operation: { id: "unit-operation", model_id: "unit-model", desired_enabled: value.enabled,
    desired_revision: value.expected_revision + 1, status: "pending", targets: [] },
})) {
  const keys = { modelAvailability: ["model-platform", "model-availability"], registry: ["reference", "model-registry"] }
  const refs = []
  const calls = []
  const invalidated = []
  let cursor = 0
  let pending = 0
  let pendingAction = null
  let error = null
  let completion = Promise.resolve()
  let sequence = 0
  let cached = { items: initial ? [initial] : [] }
  let retrySend = async operationId => ({ operation: {
    id: operationId, desired_enabled: initial.desired_enabled, desired_revision: initial.desired_revision,
    status: "pending", targets: [],
  } })
  const client = {
    isMutating: () => pending,
    cancelQueries: async () => {},
    setQueryData(_key, update) { cached = update(cached) },
    invalidateQueries({ queryKey }) { invalidated.push(queryKey); return Promise.resolve() },
  }
  const imports = {
    react: { useRef(value) { const index = cursor++; return refs[index] ??= { current: value } } },
    "react/jsx-runtime": frontendRequire("react/jsx-runtime"),
    "@tanstack/react-query": {
      useQueryClient: () => client,
      useIsMutating: () => pending,
      useMutationState: () => pending ? [pendingAction] : [],
      useMutation(options) {
        assert.equal(options.retry, false)
        return { error, mutate(action) {
          pending += 1
          pendingAction = action
          completion = Promise.resolve().then(() => options.mutationFn(action)).then(async result => {
            error = null
            await options.onSuccess?.(result)
          }, failure => {
            error = failure
            options.onError?.(failure)
          }).finally(() => { pending -= 1; options.onSettled?.() })
        } }
      },
    },
    "../../data-sources/apim/api": { ApiError, dataSource: {
      changeModelAvailability(modelId, value) { calls.push(["change", modelId, { ...value }]); return send(modelId, value) },
      retryModelAvailability(operationId, revision) { calls.push(["retry", operationId, revision]); return retrySend(operationId, revision) },
    } },
    "../../data-sources/apim/queries": { finopsKeys: keys },
    "../../lib/model-availability": { availabilityPresentation },
    "../../lib/runtime-health": runtimeHealth,
    "../../locales": { getIntlLocale: () => "en-US" },
    "../../providers/auth-provider": { useAuth: () => ({ user: { role: "owner" } }) },
    "../../providers/timezone-provider": { useTimezone: () => ({ timezone: "Asia/Shanghai" }) },
    "../../providers/auth-provider": { useAuth: () => ({ user: { role: "owner" } }) },
    "../assistant/queries": { assistantSettingsKey: ["assistant", "settings"] },
  }
  const exports = {}
  runInNewContext(component, { exports, crypto: { randomUUID: () => `00000000-0000-4000-8000-${String(++sequence).padStart(12, "0")}` },
    require: name => imports[name] ?? new Proxy({}, { get: (_target, property) => property }),
  })
  const nodes = value => Array.isArray(value) ? value.flatMap(nodes)
    : value && typeof value === "object" ? [value, ...nodes(typeof value.type === "function" ? value.type(value.props) : value.props?.children)] : []
  return {
    exports, calls, invalidated, nodes, keys,
    state: () => cached.items[0],
    sequence: () => sequence,
    settle: () => completion,
    action: () => { cursor = 0; return exports.useModelAvailabilityCommand("unit-model", cached.items[0]) },
    render: (name, props) => { cursor = 0; return exports[name](props) },
    setReadback(value) { cached = { items: value ? [value] : [] } },
    setRetry(value) { retrySend = value },
  }
}

function ready(enabled = true) {
  return readback({ status: "succeeded", desired_enabled: enabled, effective_enabled: enabled,
    effective_revision: 2, verified_at: "2026-01-01T00:00:00Z", command_ready: true })
}

test("availability read failures do not masquerade as unvalidated or cached enabled state", () => {
  for (const state of [undefined, ready()]) {
    const ui = componentHarness()
    const tree = ui.render("ModelAvailabilityStatus", {
      readback: state, readError: "HTTP 403", onOpen() {},
    })
    const rendered = ui.nodes(tree)
    assert.equal(rendered.find(node => node.type === "span").props.children, "\u72b6\u6001\u8bfb\u53d6\u5931\u8d25")
    const button = rendered.find(node => node.type === "button")
    assert.equal(button.props.title, "HTTP 403")
    assert.match(button.props.className, /failed/)
    assert.doesNotMatch(button.props.className, /registry-health/)
  }
})

test("availability detail read failures hide stale evidence and preserve genuine unvalidated state", () => {
  for (const state of [undefined, { ...ready(), operation: { id: "cached-operation", targets: [] } }]) {
    const ui = componentHarness()
    const tree = ui.render("ModelAvailabilityDialog", {
      model: { id: "unit-model", enabled: true, display_name: "Unit model" },
      registry: { runtimes: [], gateways: [] },
      readback: state, readError: true, onRefresh() {}, onClose() {},
    })
    const rendered = ui.nodes(tree)
    const facts = rendered.filter(node => node.type === "dd")
    assert.equal(facts[1].props.children, "--")
    assert.equal(facts[2].props.children, "\u72b6\u6001\u8bfb\u53d6\u5931\u8d25")
    assert.equal(facts[3].props.children, "--")
    assert.equal(facts[4].props.children, "\u72b6\u6001\u8bfb\u53d6\u5931\u8d25")
    assert.equal(rendered.some(node => node.type === "code" && node.props.children === "cached-operation"), false)
    assert.equal(rendered.find(node => node.type === "Switch").props.disabled, true)
  }
  const ui = componentHarness()
  const rendered = ui.nodes(ui.render("ModelAvailabilityDialog", {
    model: { id: "unit-model", enabled: true, display_name: "Unit model" },
    registry: { runtimes: [], gateways: [] },
    readError: false, onRefresh() {}, onClose() {},
  }))
  const facts = rendered.filter(node => node.type === "dd")
  assert.equal(facts[2].props.children, "\u672a\u9a8c\u8bc1")
  assert.equal(facts[4].props.children, "\u672a\u9a8c\u8bc1")
})

test("a forbidden availability dialog explains access without stale state or a retry loop", () => {
  const ui = componentHarness()
  const rendered = ui.nodes(ui.render("ModelAvailabilityDialog", {
    model: { id: "unit-model", enabled: true, display_name: "Unit model" },
    registry: { runtimes: [], gateways: [] },
    readback: { ...ready(), operation: { id: "cached-operation", targets: [] } },
    readError: false, readForbidden: true, onRefresh() {}, onClose() {},
  }))
  const facts = rendered.filter(node => node.type === "dd")
  assert.equal(facts[1].props.children, "--")
  assert.equal(facts[2].props.children, "未验证")
  assert.equal(rendered.some(node => node.type === "code" && node.props.children === "cached-operation"), false)
  assert.equal(rendered.find(node => node.type === "Switch").props.disabled, true)
  const notice = rendered.find(node => node.type === "RegistryNoticeBanner").props.notice
  assert.equal(notice.text, "当前账号无权读取模型启停状态")
  assert.equal(notice.actionLabel, undefined)
  assert.equal(rendered.some(node => node.type === "Button" && node.props.children?.includes?.("刷新状态")), false)
})

function readback(patch = {}) {
  return {
    model_id: "unit-model", desired_enabled: false, desired_revision: 2,
    effective_enabled: true, effective_revision: 1, verified_at: null,
    status: "pending", command_ready: false, reason: null, operation: null,
    ...patch,
  }
}

for (const status of ["pending", "projected", "partial"]) {
  test(`${status} keeps desired state separate from verified state and prevents another command`, () => {
    const state = availabilityPresentation(readback({ status }))
    assert.equal(state.checked, false)
    assert.equal(state.verified, false)
    assert.equal(state.inFlight, true)
    assert.equal(state.canChange, false)
    assert.equal(availabilityRefetchInterval([readback({ status })]), 2000)
  })
}

for (const patch of [{ effective_revision: 1 }, { effective_enabled: true }, { verified_at: null }]) {
  test(`a success label without exact proof stays unknown: ${Object.keys(patch)[0]}`, () => {
    const state = availabilityPresentation(readback({
      status: "succeeded", effective_revision: 2, effective_enabled: false,
      verified_at: "2026-01-01T00:00:00Z", ...patch,
    }))
    assert.equal(state.state, "unknown")
    assert.equal(state.verified, false)
  })
}

test("only a current verified revision can present effective success", () => {
  const state = availabilityPresentation(readback({
    status: "succeeded", effective_revision: 2, effective_enabled: false,
    verified_at: "2026-01-01T00:00:00Z", command_ready: true,
  }))
  assert.equal(state.verified, true)
  assert.equal(state.canChange, true)
  assert.equal(state.checked, false)
})

test("missing backend and polling errors retain unknown state without hot retries", () => {
  const state = availabilityPresentation(undefined, false, true)
  assert.equal(state.checked, true)
  assert.equal(state.state, "unknown")
  assert.equal(state.canChange, false)
  assert.equal(availabilityRefetchInterval(undefined), false)
  assert.equal(availabilityRefetchInterval([readback()], new Error("offline")), 15000)
})

test("idle model statuses never poll, including empty, failed and unverified reads", () => {
  assert.equal(availabilityRefetchInterval([]), false)
  for (const status of ["succeeded", "failed", "unknown"]) {
    assert.equal(availabilityRefetchInterval([readback({ status })]), false)
    assert.equal(availabilityRefetchInterval([readback({ status })], new Error("offline")), false)
  }
  assert.equal(availabilityRefetchInterval([readback({
    reason: "model_availability_capability_unverified", operation: null,
  })]), false)
  assert.equal(availabilityRefetchInterval([ready(), readback()]), 2000)
})

test("model management owning queries do not refresh on focus or reconnect", () => {
  const exports = {}
  const personalReader = () => ({ items: [] })
  const imports = {
    "@tanstack/react-query": { queryOptions: options => options, infiniteQueryOptions: options => options },
    "../../api/cache-policies": { cachePolicies: { aggregate: { staleTime: 300000 } } },
    "../../api/user-settings": { userSettingsApi: { modelAvailability: personalReader } },
    "../../lib/model-availability": { availabilityRefetchInterval },
    "../../lib/timezone": { resolveTimezone: value => value },
    "./api": { dataSource: new Proxy({}, { get: () => () => {} }), usageWindow: () => ({}) },
  }
  runInNewContext(queriesComponent, { exports, require: name => imports[name] })
  const queries = exports.finopsQueries
  for (const options of [queries.registry(), queries.apimTargetTopologies(), queries.modelAvailability(),
    queries.gatewayPublications(), queries.gatewayPublication("unit-publication"),
    queries.gatewayProgramUpgradePreview("unit-gateway"), queries.gatewayReleaseOperation("unit-operation")]) {
    assert.equal(options.refetchOnWindowFocus, false)
    assert.equal(options.refetchOnReconnect, false)
  }
  const availability = queries.modelAvailability()
  const personal = queries.modelAvailability("user-a")
  assert.deepEqual([...personal.queryKey], ["user-settings", "user-a", "model-availability"])
  assert.equal(personal.queryFn, personalReader)
  assert.notDeepEqual([...personal.queryKey], [...queries.modelAvailability("user-b").queryKey])
  assert.notEqual(personal.queryFn, availability.queryFn)
  assert.equal(personal.refetchInterval({ state: { data: { items: [readback()] } } }), 2000)
  assert.equal(availability.refetchInterval({ state: { data: { items: [ready()] } } }), false)
  assert.equal(availability.refetchInterval({ state: { data: { items: [readback()] } } }), 2000)
  for (const options of [availability, personal]) {
    assert.equal(options.refetchInterval({
      state: { data: { items: [readback()] }, error: new ApiError(503) },
    }), 15000)
  }
  const publications = queries.gatewayPublications()
  const publication = queries.gatewayPublication("unit-publication")
  for (const status of ["active", "failed", "awaiting_authorization", "rolled_back", "superseded"]) {
    assert.equal(publications.refetchInterval({ state: { data: { items: [{ status }] } } }), false)
    assert.equal(publication.refetchInterval({ state: { data: { status } } }), false)
  }
  assert.equal(publications.refetchInterval({ state: { data: { items: [{ status: "queued" }] } } }), 2000)
  assert.equal(publication.refetchInterval({ state: { data: { status: "publishing" } } }), 2000)
})

test("retry requires the existing failed operation and fresh command readiness", () => {
  assert.equal(availabilityPresentation(readback({ status: "failed" })).canRetry, false)
  const failed = readback({ status: "failed", command_ready: true, operation: { id: "unit-operation" } })
  assert.equal(availabilityPresentation(failed).canRetry, true)
  assert.equal(availabilityPresentation(failed, true).canRetry, false)
  assert.equal(availabilityPresentation({ ...failed, command_ready: false }).canRetry, false)
})

test("the actual command hook deduplicates clicks and never promotes accepted state to effective success", async () => {
  const harness = componentHarness(ready())
  const action = harness.action()
  action.change()
  action.change()
  await harness.settle()
  assert.equal(harness.calls.length, 1)
  const [kind, model, command] = harness.calls[0]
  assert.equal(kind, "change")
  assert.equal(model, "unit-model")
  assert.equal(command.enabled, false)
  assert.equal(command.expected_revision, 2)
  assert.match(command.idempotency_key, /^[a-f0-9-]{36}$/)
  assert.equal(harness.state().status, "pending")
  assert.equal(harness.state().desired_enabled, false)
  assert.equal(harness.state().effective_enabled, true)
  assert.equal(harness.state().effective_revision, 2)
  assert.equal(harness.action().canChange, false)
  assert.deepEqual(harness.invalidated, [harness.keys.registry, harness.keys.modelAvailability])
})

test("an uncertain command reuses its idempotency key while a version conflict clears it", async () => {
  let failure = new Error("offline")
  const harness = componentHarness(ready(), async () => { throw failure })
  harness.action().change()
  await harness.settle()
  assert.equal(harness.action().error, "请求结果未确认，请刷新状态。")
  harness.action().change()
  await harness.settle()
  assert.equal(harness.calls[0][2].idempotency_key, harness.calls[1][2].idempotency_key)
  failure = new ApiError(409)
  harness.action().change()
  await harness.settle()
  assert.equal(harness.action().error, "模型状态已变化，请刷新后重试。")
  harness.setReadback({ ...ready(false), desired_revision: 3, effective_revision: 3 })
  harness.action().change()
  await harness.settle()
  assert.notEqual(harness.calls[3][2].idempotency_key, harness.calls[0][2].idempotency_key)
  assert.equal(harness.calls[3][2].expected_revision, 3)
  assert.equal(harness.calls[3][2].enabled, true)
})

test("retry addresses the existing failed operation instead of creating another change", async () => {
  const harness = componentHarness(readback({ status: "failed", command_ready: true,
    operation: { id: "existing-operation", targets: [] } }))
  harness.action().retry()
  await harness.settle()
  assert.deepEqual(harness.calls, [["retry", "existing-operation", 2]])
  assert.equal(harness.sequence(), 0)
  assert.equal(harness.state().operation.id, "existing-operation")
})

test("missing, in-flight and mismatched readbacks cannot issue a command", async () => {
  for (const state of [undefined, readback(), readback({ status: "partial" }), { ...ready(), model_id: "other-model" }]) {
    const harness = componentHarness(state)
    harness.action().change()
    await harness.settle()
    assert.equal(harness.calls.length, 0)
  }
})

test("the actual Switch exposes desired direction, busy state and unavailable guard", () => {
  const harness = componentHarness()
  const pending = harness.render("ModelAvailabilitySwitch", { readback: readback(), registryEnabled: true, onChange() {} })
  assert.equal(pending.props.checked, false)
  assert.equal(pending.props.disabled, true)
  assert.equal(pending.props["aria-busy"], true)
  const missing = harness.render("ModelAvailabilitySwitch", { registryEnabled: true, onChange() {} })
  assert.equal(missing.props.checked, true)
  assert.equal(missing.props.disabled, true)
  const available = harness.render("ModelAvailabilitySwitch", { readback: ready(), registryEnabled: true, onChange() {} })
  assert.equal(available.props.disabled, false)
  assert.equal(available.props["aria-label"], "停用此模型")
})

test("the detail keeps target evidence and old verified state separate from the requested state", () => {
  const current = readback({ status: "partial", operation: { id: "existing-operation", targets: [
    { target_id: "managed", status: "verified", verified_at: "2026-01-01T00:00:00Z", reason: null },
    { target_id: "edge", status: "unknown", verified_at: null, reason: "self_hosted_node_coverage_unverified" },
  ] } })
  const harness = componentHarness(current)
  const content = harness.nodes(harness.render("ModelAvailabilityDialog", {
    model: { id: "unit-model", display_name: "Unit model", enabled: true, runtime_id: "connection" },
    registry: { gateways: [{ id: "managed", name: "Managed" }, { id: "edge", name: "Edge" }],
      runtimes: [{ id: "connection", health_status: "available" }] },
    readback: current, readError: false, onRefresh() {}, onClose() {},
  }))
  assert.deepEqual(content.filter(node => node.type === "dd").slice(0, 4).map(node => node.props.children), ["已停用", 2, "已启用", 1])
  assert.equal(content.filter(node => node.type === "li").length, 2)
  assert.ok(content.some(node => node.type === "span" && node.props.children === "部分生效"))
  assert.ok(!content.some(node => node.type === "span" && node.props.children === "正在停用"))
  assert.ok(content.some(node => node.type === "p" && node.props.children === "自托管节点覆盖尚未验证"))
  assert.equal(content.find(node => node.type === "Switch").props.disabled, true)
})

test("verified status uses the existing health indicator without promoting unknown state", () => {
  const harness = componentHarness()
  for (const enabled of [true, false]) {
    const result = harness.render("ModelAvailabilityStatus", { readback: ready(enabled) })
    assert.equal(result.props.className, `model-availability-status succeeded registry-health ${enabled ? "available" : "unavailable"}`)
    assert.ok(harness.nodes(result).some(node => node.type === "i" && node.props["aria-hidden"] === "true"))
  }
  for (const status of ["pending", "partial", "failed", "unknown"]) {
    const result = harness.render("ModelAvailabilityStatus", { readback: readback({ status }) })
    assert.equal(result.props.className.includes("registry-health"), false)
  }
})

test("availability details use the selected timezone and historical diagnostic health", () => {
  const current = ready()
  const harness = componentHarness(current)
  const runtime = { id: "connection", enabled: true, health_status: "available", diagnostic: {
    runtime_id: "connection", status: "available", outcome: "passed", checked_at: "2026-01-01T00:00:00Z",
    configuration_status: "changed", configuration_fingerprint: "unit", selection: null,
  } }
  const content = harness.nodes(harness.render("ModelAvailabilityDialog", {
    model: { id: "unit-model", display_name: "Unit model", enabled: true, runtime_id: "connection" },
    registry: { gateways: [], runtimes: [runtime] }, readback: current,
    readError: false, onRefresh() {}, onClose() {},
  }))
  const facts = content.filter(node => node.type === "dd")
  assert.equal(facts[4].props.children, new Date(current.verified_at).toLocaleString("en-US", { timeZone: "Asia/Shanghai" }))
  assert.equal(facts[5].props.children, "当前配置待验证")
  assert.equal(facts[5].props.title, undefined)
  const tooltip = content.find(node => node.type === "RuntimeHealthTooltip")
  assert.equal(tooltip.props.runtime, runtime)
  assert.match(runtimeHealth.runtimeHealthDescription(tooltip.props.runtime), /历史结果不代表当前配置/)
})

test("a disabled default blocks automatic invocation selection but not an explicit enabled model", () => {
  const models = [
    { id: "default", enabled: false, is_default: true, capabilities: ["chat"] },
    { id: "other", enabled: true, is_default: false, capabilities: ["chat"] },
  ]
  assert.equal(resolveInvocationModel(models, null, false), undefined)
  assert.equal(resolveInvocationModel(models, "default", false), undefined)
  assert.equal(resolveInvocationModel(models, "other", false), models[1])
})

test("invocation targets follow the person's model policy", () => {
  // Listing a model the person may not call only produced a 403 on invoke.
  const open = { id: "open", assignment_required: false }
  const restricted = { id: "restricted", assignment_required: true }
  assert.deepEqual([open, restricted].filter(model => personMayInvoke(model, null)), [open])
  assert.deepEqual([open, restricted].filter(model => personMayInvoke(model, new Set(["restricted"]))), [restricted])
  assert.deepEqual([open, restricted].filter(model => personMayInvoke(model, new Set())), [])
})

test("assistant settings preserve an unavailable pin when changing auto-title", async () => {
  const writes = []
  const value = { model_id: "disabled-model", model_available: false, effective_model_id: null,
    effective_model_name: null, auto_title: true, available_models: [{ id: "other", display_name: "Other", runtime_name: "Connection" }] }
  const imports = {
    react: { useState: () => [draft, value => { draft = value }], useEffect() {} },
    "react/jsx-runtime": frontendRequire("react/jsx-runtime"),
    "@tanstack/react-query": {
      useQueryClient: () => ({ setQueryData() {} }),
      useQuery: () => ({ data: value, isPending: false }),
      useMutation: options => ({ isPending: false, reset() {}, mutate: payload => options.mutationFn(payload) }),
    },
    "../components/assistant/api": { assistantApi: { saveSettings: async payload => { writes.push(payload); return value } } },
    "../components/assistant/queries": { assistantSettingsKey: ["assistant", "settings"], assistantSettingsQuery: () => ({}) },
    "../components/assistant/settings-update": assistantSettings,
  }
  let draft = null
  const exports = {}
  runInNewContext(settingsComponent, { exports, require: name => imports[name] ?? new Proxy({}, { get: (_target, key) => key }) })
  const render = () => exports.AssistantSection({ editor: exports.useAssistantEditor(true), canEdit: true })
  const nodes = componentHarness().nodes(render())
  assert.equal(nodes.find(node => node.type === "Select").props.value, "disabled-model")
  const option = nodes.find(node => node.type === "SelectItem" && node.props.value === "disabled-model")
  assert.equal(option.props.disabled, true)
  assert.equal(option.props.children, "指定模型不可用")
  await nodes.find(node => node.type === "Switch").props.onCheckedChange(false)
  assert.equal(writes.length, 0)
  componentHarness().nodes(render()).find(node => node.type === "form").props.onSubmit({ preventDefault() {} })
  assert.deepEqual(JSON.parse(JSON.stringify(writes)), [{ model_id: "disabled-model", auto_title: false }])
})

function settingsPageHarness(user) {
  const states = []
  const queries = []
  let cursor = 0
  const value = { model_id: "unit-model", auto_title: true, model_available: true,
    available_models: [{ id: "unit-model", display_name: "Unit model", runtime_name: "unit" }] }
  const harness = { user, queries }
  const imports = {
    react: {
      useState(initial) {
        const index = cursor++
        if (!(index in states)) states[index] = typeof initial === "function" ? initial() : initial
        return [states[index], next => { states[index] = next }]
      },
      useEffect() {},
    },
    "react/jsx-runtime": frontendRequire("react/jsx-runtime"),
    "@base-ui/react/tabs": { Tabs: { Root: "TabsRoot", List: "TabsList", Tab: "TabsTab", Panel: "TabsPanel" } },
    "@tanstack/react-query": {
      useQueryClient: () => ({ setQueryData() {} }),
      useQuery(options) { queries.push(options); return { data: value, isPending: false } },
      useMutation: () => ({ isPending: false, reset() {}, mutate() { assert.fail("Unexpected settings write") } }),
    },
    "../components/assistant/queries": { assistantSettingsKey: ["assistant", "settings"], assistantSettingsQuery: () => ({}) },
    "../components/assistant/settings-update": assistantSettings,
    "../lib/menu-access": menuAccess,
    "../providers/auth-provider": { useAuth: () => ({ user: harness.user }) },
    "../providers/theme-provider": { useTheme: () => ({ preference: "system", resolvedTheme: "light" }) },
    "../locales/index": { useLocale: () => ({ locale: "en" }) },
    "../providers/timezone-provider": { useTimezone: () => ({ preference: "browser", browserTimezone: "UTC" }) },
    "../providers/data-refresh-provider": { useDataRefresh: () => ({ minutes: 5, label: "5 minutes", persisted: true }) },
    "../lib/data-refresh": { DATA_REFRESH_OPTIONS: [] },
  }
  const exports = {}
  runInNewContext(settingsComponent, { exports, require: name => imports[name] ?? new Proxy({}, { get: (_target, key) => key }) })
  harness.render = dataSource => {
    cursor = 0
    return exports.SettingsPage({ dataSource, onToggleSidebar() {} })
  }
  harness.nodes = componentHarness().nodes
  return harness
}

test("settings preferences are reachable for every authenticated role without granting other menus", () => {
  assert.equal(menuAccess.canAccessMenu(null, "settings"), false)
  for (const group of ["user", "team_admin", "department_admin", "organization_admin"]) {
    const user = { role: "member", menu_permission_groups: [group], menu_permissions: ["user-settings", "finops-invoke"] }
    assert.equal(menuAccess.canAccessMenu(user, "settings"), true, group)
    assert.equal(menuAccess.canAccessSettingsConfiguration(user), false, group)
    assert.equal(menuAccess.hasMenuPermission(user, "models"), false, group)
    assert.equal(menuAccess.canAccessMenu(user, "permission-management"), false, group)
  }
})

test("ungranted settings users only mount preferences and never enable assistant configuration reads", () => {
  for (const dataSource of ["apim", "github-copilot"]) {
    const harness = settingsPageHarness({ role: "member", menu_permissions: [] })
    const tree = harness.render(dataSource)
    const nodes = harness.nodes(tree)
    assert.equal(tree.props.value, "preferences")
    assert.deepEqual(nodes.filter(node => node.type === "TabsTab").map(node => node.props.value), ["preferences"])
    assert.deepEqual(nodes.filter(node => node.type === "TabsPanel").map(node => node.props.value), ["preferences"])
    assert.equal(harness.queries.at(-1).enabled, false)
  }
})

test("existing settings grants preserve read-only configuration while only Owner can edit", () => {
  for (const role of ["owner", "member"]) {
    const user = { role, menu_permissions: role === "owner" ? [] : ["settings"] }
    const harness = settingsPageHarness(user)
    harness.render("apim").props.onValueChange("assistant")
    const nodes = harness.nodes(harness.render("apim"))
    assert.equal(harness.queries.at(-1).enabled, true)
    assert.deepEqual(nodes.filter(node => node.type === "TabsTab").map(node => node.props.value), ["preferences", "assistant"])
    assert.equal(nodes.find(node => node.type === "Select").props.disabled, role !== "owner")
    assert.equal(nodes.some(node => node.type === "Button" && node.props.title === "保存"), role === "owner")
    const copilot = settingsPageHarness(user)
    assert.equal(copilot.render("github-copilot").props.value, "copilot")
  }
})

test("revoking settings configuration access immediately removes a previously active assistant pane", () => {
  const harness = settingsPageHarness({ role: "member", menu_permissions: ["settings"] })
  harness.render("apim").props.onValueChange("assistant")
  assert.equal(harness.render("apim").props.value, "assistant")
  harness.user = { role: "member", menu_permissions: [] }
  const tree = harness.render("apim")
  assert.equal(tree.props.value, "preferences")
  assert.equal(harness.queries.at(-1).enabled, false)
  assert.deepEqual(harness.nodes(tree).filter(node => node.type === "TabsPanel").map(node => node.props.value), ["preferences"])
})
