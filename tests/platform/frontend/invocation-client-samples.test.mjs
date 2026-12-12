import assert from "node:assert/strict"
import { spawnSync } from "node:child_process"
import { createRequire } from "node:module"
import test from "node:test"
import { fileURLToPath } from "node:url"
import { runInNewContext } from "node:vm"

import { clientSampleFor, gatewayApiOperations, modelSampleOperations, operationSampleModels } from "../../../frontend/src/lib/application-client-samples.ts"
import * as invocationTopology from "../../../frontend/src/lib/gateway-topology.ts"

const endpoint = "https://gateway.example.test/llm"
const headers = { "x-user-id": "person@example.test", "x-project-id": "project-unit" }
const messages = [{ role: "user", content: "User's \"quoted\" prompt\nwith a second line" }]
const cases = [
  { operation: "chat_completions", payload: { model: "direct-model", messages, max_completion_tokens: 2048, stream: false } },
  { operation: "chat_completions", payload: { model: "Unit Router", messages, max_tokens: 512, stream: false } },
  { operation: "decision", payload: { model: "decision-model", state: { service: "checkout", errors: 5 }, questions: { urgent: { type: "noul", instructions: "Escalate?" } } } },
  { operation: "decision", payload: { model: "decision-model", state: "The checkout service is unavailable.", questions: { team: { type: "choice", instructions: "Which team?", criteria: { engineering: "Errors" } } } } },
  { operation: "image_generations", payload: { model: "image-model", prompt: messages[0].content, size: "1024x1024", quality: "low", n: 1, stream: false } },
]

test("linked personal invocation does not require management projects or fabricate identities", async () => {
  const require = createRequire(new URL("../../../frontend/package.json", import.meta.url))
  const { rolldown } = await import(require.resolve("rolldown"))
  const entry = fileURLToPath(new URL("../../../frontend/src/data-sources/apim/pages/dashboard-invocation.tsx", import.meta.url))
  const bundle = await rolldown({ input: entry, external: name => name !== entry, transform: { jsx: { runtime: "automatic" } } })
  let code
  try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
  const model = { id: "model-unit", runtime_id: "runtime-unit", provider_id: "provider-unit", enabled: true,
    is_default: true, family_key: "generic", capabilities: ["chat"], model_key: "unit-model", display_name: "Unit model" }
  const registry = { models: [model], gateways: [{ id: "gateway-unit", enabled: true, is_default: true,
    implementation: "apim", base_url: "https://gateway.example.test/llm" }], runtimes: [{ id: "runtime-unit",
    gateway_profile_id: "gateway-unit", name: "Unit runtime", config: { max_tokens_field: "max_tokens" } }] }
  const entities = { organizations: [{ id: "org-unit", name: "Unit organization" }],
    departments: [{ id: "department-unit", name: "Unit department", parent_id: "org-unit" }],
    projects: [], agents: [], users: [], invocation_testers: [] }
  const states = [], exports = {}, requests = []
  let cursor = 0, policiesReady = true
  let user = { email: "member@example.test", name: "Member", role: "member", governance_user_id: "stable-person-unit" }
  const queries = { registry: () => ({ kind: "registry" }), assignedModelRouters: () => ({ kind: "routers" }),
    apimTargetTopologies: () => ({ kind: "topology" }) }
  runInNewContext(code, { exports, crypto: { randomUUID: () => "unit-request" }, require(name) {
    if (name === "react") return { useEffect() {}, useMemo: callback => callback(), useState(initial) {
      const index = cursor++
      if (!(index in states)) states[index] = typeof initial === "function" ? initial() : initial
      return [states[index], value => { states[index] = typeof value === "function" ? value(states[index]) : value }]
    } }
    if (name === "react/jsx-runtime") return require(name)
    if (name === "@tanstack/react-query") return { useQueryClient: () => ({}), useQuery(options) {
      return { isLoading: false, isSuccess: policiesReady, data: options.kind === "registry" ? registry : options.kind === "routers" ? { items: [] }
        : options.kind === "topology" ? undefined : { items: [{ scope_type: "user", scope_id: user.governance_user_id ?? user.email,
          model_policy_configured: true, allowed_model_ids: [model.id] }] } }
    } }
    if (name === "../../../providers/auth-provider") return { useAuth: () => ({ user }) }
    if (name === "../../../lib/gateway-topology") return invocationTopology
    if (name === "../../../lib/application-client-samples") return { clientSampleFor: () => "unit sample" }
    if (name === "../queries") return { finopsQueries: queries, finopsKeys: { budgets: period => ["budgets", period] }, invalidateFinOps() {} }
    if (name === "../api") return { dataSource: { budgets() {}, async invokeModel(request) {
      requests.push(request)
      return { usage: { input_tokens: 1, cached_tokens: 0, output_tokens: 1 } }
    } } }
    if (name === "./dashboard-shared") return { compact: String, formatLatency: String, queryError: String }
    return new Proxy({}, { get: (_target, key) => key })
  } })
  const find = (node, predicate) => {
    if (!node || typeof node !== "object") return undefined
    if (predicate(node)) return node
    return [node.props?.children].flat(Infinity).map(child => find(child, predicate)).find(Boolean)
  }
  const render = () => { cursor = 0; return exports.AgentInvocation({ entities }) }
  const submit = () => find(render(), node => node.type === "button" && node.props.className === "primary-button" && node.props.onClick)
  const linked = submit()
  assert.ok(linked)
  assert.equal(linked.props.disabled, false)
  await linked.props.onClick()
  assert.equal(requests.length, 1)
  assert.equal(requests[0].metadata.user_id, "stable-person-unit")
  assert.equal(requests[0].metadata.project_id, "unattributed")
  assert.equal(requests[0].metadata.agent_id, "unattributed")
  states.length = 0
  policiesReady = false
  assert.equal(submit().props.disabled, true)
  assert.equal(requests.length, 1)
  policiesReady = true
  states.length = 0
  user = { email: "member@example.test", name: "Member", role: "member" }
  assert.equal(submit().props.disabled, true)
  assert.equal(requests.length, 1)
  states.length = 0
  user = { email: "member@example.test", name: "Member", role: "member", governance_user_id: "stable-person-unit" }
  entities.organizations = []
  assert.equal(submit().props.disabled, true)
  assert.equal(requests.length, 1)
  states.length = 0
  entities.departments = []
  assert.equal(submit().props.disabled, true)
  assert.equal(requests.length, 1)
})

for (const { operation, payload } of cases) {
  test(`JavaScript preserves the current ${payload.model} request without sending it`, async () => {
    const sample = clientSampleFor("javascript", endpoint + "/", payload.model, operation, { payload, headers })
    let captured
    await runInNewContext(`(async () => { ${sample} })()`, {
      process: { env: { TURNSTILE_APIM_KEY: "unit-test-placeholder" } },
      console: { log() {} },
      fetch: async (url, request) => {
        captured = { url, headers: request.headers, payload: JSON.parse(request.body) }
        return { ok: true, json: async () => ({}) }
      },
    })
    assert.equal(captured.url, endpoint + gatewayApiOperations().find(item => item.id === operation).path)
    assert.deepEqual(captured.payload, payload)
    assert.equal(captured.headers["x-user-id"], headers["x-user-id"])
    assert.equal(captured.headers["x-project-id"], headers["x-project-id"])
    assert.equal(captured.headers["Ocp-Apim-Subscription-Key"], "unit-test-placeholder")
    assert.ok(!sample.includes("unit-test-placeholder"))
  })
}

test("shell and Python samples preserve quotes, line breaks, and native payloads", () => {
  const samples = cases.flatMap(({ operation, payload }) => ["bash", "python"].map(language => ({
    language,
    sample: clientSampleFor(language, endpoint, payload.model, operation, { payload, headers }),
    payload,
    headers,
  })))
  const result = spawnSync("uv", ["run", "--frozen", "--offline", "python", "-c", `
import ast, json, shlex, sys
for item in json.load(sys.stdin):
    if item["language"] == "bash":
        arguments = shlex.split(item["sample"])
        actual = json.loads(arguments[arguments.index("--data-raw") + 1])
        for name, value in item["headers"].items():
            assert name + ": " + value in arguments
    else:
        tree = ast.parse(item["sample"])
        assignment = next(node for node in tree.body if isinstance(node, ast.Assign) and node.targets[0].id == "payload")
        actual = json.loads(ast.literal_eval(assignment.value.args[0]))
    assert actual == item["payload"], item["language"]
`], { cwd: new URL("../../../", import.meta.url), input: JSON.stringify(samples), encoding: "utf8" })
  assert.equal(result.status, 0, result.stderr)
})

test("all existing subscription operations retain their endpoints and key variable", () => {
  for (const language of ["bash", "python", "javascript"]) {
    for (const operation of gatewayApiOperations()) {
      const sample = clientSampleFor(language, endpoint, "published-model", operation.id)
      assert.ok(sample.includes(endpoint + operation.path))
      assert.ok(sample.includes("TURNSTILE_APIM_KEY"))
      assert.ok(!sample.includes("x-user-id"))
      if (operation.id === "models") assert.ok(!sample.includes("--data-raw"))
    }
  }
})

test("each sample operation offers only the models whose capability can serve it", () => {
  const chat = { id: "chat", capabilities: ["chat", "streaming"] }
  const image = { id: "image", capabilities: ["image_generation"] }
  const decision = { id: "decision", capabilities: ["decision"] }
  const models = [chat, image, decision]

  assert.deepEqual(operationSampleModels(models, "image_generations"), [image])
  assert.deepEqual(operationSampleModels(models, "chat_completions"), [chat])
  assert.deepEqual(operationSampleModels(models, "decision"), [decision])
  assert.deepEqual(operationSampleModels(models, "models"), models)
  assert.deepEqual(operationSampleModels([chat], "image_generations"), [])
})

test("copy success expires after two seconds and repeated copies restart the feedback", async () => {
  const require = createRequire(new URL("../../../frontend/package.json", import.meta.url))
  const { rolldown } = await import(require.resolve("rolldown"))
  const entry = fileURLToPath(new URL("../../../frontend/src/components/finops/application-client-quickstart.tsx", import.meta.url))
  const bundle = await rolldown({ input: entry, external: name => name !== entry, transform: { jsx: { runtime: "automatic" } } })
  let code
  try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }

  const states = [], timers = new Map(), exports = {}
  let cursor = 0, now = 0, nextTimer = 0, dependencies, cleanup, rejectClipboard = false
  const hooks = {
    useState(initial) {
      const index = cursor++
      if (!(index in states)) states[index] = initial
      return [states[index], value => { states[index] = value }]
    },
    useEffect(effect, nextDependencies) {
      if (!dependencies || nextDependencies.some((value, index) => value !== dependencies[index])) {
        cleanup?.()
        dependencies = nextDependencies
        cleanup = effect()
      }
    },
  }
  runInNewContext(code, { exports,
    window: {
      setTimeout(callback, delay) { const id = ++nextTimer; timers.set(id, { callback, deadline: now + delay }); return id },
      clearTimeout(id) { timers.delete(id) },
    },
    navigator: { clipboard: { async writeText() { if (rejectClipboard) throw new Error("denied") } } },
    require(name) {
      if (name === "react") return hooks
      if (name === "react/jsx-runtime") return require(name)
      if (name === "lucide-react") return { Check: "Check", Copy: "Copy", Code2: "Code2", WrapText: "WrapText" }
      if (name.startsWith("highlight.js/")) return { registerLanguage() {}, highlight: value => ({ value }) }
      if (name === "../ui/button") return { Button: "button" }
      return {}
    },
  })
  const render = () => {
    cursor = 0
    const client = exports.ClientSampleCode({ endpoint, sampleForLanguage: () => "unit sample" })
    const shared = find(client, node => node.type === exports.SampleCodeBlock)
    return exports.SampleCodeBlock(shared.props)
  }
  const find = (node, predicate) => {
    if (!node || typeof node !== "object") return undefined
    if (predicate(node)) return node
    return [node.props?.children].flat(Infinity).map(child => find(child, predicate)).find(Boolean)
  }
  const copyButton = tree => find(tree, node => node.props?.className === "application-quickstart-copy")
  const isCopied = () => copyButton(render()).props.children.type === "Check"
  const advance = milliseconds => {
    now += milliseconds
    for (const [id, timer] of timers) if (timer.deadline <= now) { timers.delete(id); timer.callback() }
  }
  const copy = async () => {
    copyButton(render()).props.onClick()
    await new Promise(resolve => setImmediate(resolve))
    render()
  }

  assert.equal(isCopied(), false)
  await copy()
  assert.equal(isCopied(), true)
  advance(1999)
  assert.equal(isCopied(), true)
  advance(1)
  assert.equal(isCopied(), false)
  await copy()
  advance(1000)
  await copy()
  assert.equal(timers.size, 1)
  advance(1999)
  assert.equal(isCopied(), true)
  advance(1)
  assert.equal(isCopied(), false)
  await copy()
  find(render(), node => node.props?.children === "Python").props.onClick()
  assert.equal(isCopied(), false)
  assert.equal(timers.size, 0)
  rejectClipboard = true
  await copy()
  assert.ok(find(render(), node => node.props?.role === "alert"))
  assert.equal(timers.size, 0)
  rejectClipboard = false
  await copy()
  assert.equal(timers.size, 1)
  cleanup()
  assert.equal(timers.size, 0)
})

test("shared code rendering highlights setup languages, escapes placeholders and copies raw scripts", async () => {
  const require = createRequire(new URL("../../../frontend/package.json", import.meta.url))
  const { rolldown } = await import(require.resolve("rolldown"))
  const entry = fileURLToPath(new URL("../../../frontend/src/components/finops/application-client-quickstart.tsx", import.meta.url))
  const bundle = await rolldown({ input: entry, external: name => name !== entry, transform: { jsx: { runtime: "automatic" } } })
  let code
  try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }

  const states = [], exports = {}, copied = []
  let cursor = 0, language = "powershell"
  const scripts = {
    powershell: '$tenant = "<TENANT_ID>"\nWrite-Output "ready"',
    bash: "printf '<API_OBJECT_ID>'",
    python: 'identity = "<PUBLISHER_OBJECT_ID>"',
  }
  runInNewContext(code, { exports,
    navigator: { clipboard: { async writeText(value) { copied.push(value) } } },
    require(name) {
      if (name === "react") return { useEffect() {}, useState(initial) {
        const index = cursor++
        if (!(index in states)) states[index] = initial
        return [states[index], value => { states[index] = value }]
      } }
      if (name === "react/jsx-runtime" || name.startsWith("highlight.js/")) return require(name)
      if (name === "lucide-react") return { Check: "Check", Copy: "Copy", Code2: "Code2", WrapText: "WrapText" }
      if (name === "../ui/button") return { Button: "button" }
      return {}
    },
  })
  const find = (node, predicate) => {
    if (!node || typeof node !== "object") return undefined
    if (predicate(node)) return node
    return [node.props?.children].flat(Infinity).map(child => find(child, predicate)).find(Boolean)
  }
  const render = () => {
    cursor = 0
    return exports.SampleCodeBlock({
      language, sample: scripts[language], onLanguageChange: value => { language = value },
      languageOptions: Object.keys(scripts).map(id => ({ id, label: id })),
    })
  }
  for (const next of Object.keys(scripts)) {
    find(render(), node => node.type === "button" && node.props.children === next).props.onClick()
    const tree = render()
    const highlighted = find(tree, node => node.type === "code").props.dangerouslySetInnerHTML.__html
    assert.match(highlighted, /hljs-string/)
    assert.match(highlighted, /&lt;/)
    assert.doesNotMatch(highlighted, /<(TENANT_ID|API_OBJECT_ID|PUBLISHER_OBJECT_ID)>/)
    find(tree, node => node.props?.className === "application-quickstart-copy").props.onClick()
    await new Promise(resolve => setImmediate(resolve))
    assert.equal(copied.at(-1), scripts[next])
  }
  const wrap = tree => find(tree, node => node.props?.className === "application-quickstart-wrap")
  assert.equal(wrap(render()).props["aria-pressed"], false)
  wrap(render()).props.onClick()
  assert.equal(find(render(), node => node.type === "pre").props["data-wrap"], true)
})

test("subscription samples offer only operations the model's API format serves", async () => {
  const require = createRequire(new URL("../../../frontend/package.json", import.meta.url))
  const { rolldown } = await import(require.resolve("rolldown"))
  const entry = fileURLToPath(new URL("../../../frontend/src/components/finops/application-client-quickstart.tsx", import.meta.url))
  const bundle = await rolldown({ input: entry, external: name => name !== entry, transform: { jsx: { runtime: "automatic" } } })
  let code
  try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
  const states = [], exports = {}
  let cursor = 0
  runInNewContext(code, { exports, require(name) {
    if (name === "react") return { useEffect() {}, useState(initial) {
      const index = cursor++
      if (!(index in states)) states[index] = initial
      return [states[index], value => { states[index] = value }]
    } }
    if (name === "react/jsx-runtime") return require(name)
    if (name === "../../lib/application-client-samples") {
      return { clientSampleFor, gatewayApiOperations, modelSampleOperations, operationSampleModels }
    }
    if (name === "../ui/select") return { Select: "Select", SelectContent: "SelectContent", SelectItem: "SelectItem", SelectTrigger: "SelectTrigger", SelectValue: "SelectValue" }
    if (name.startsWith("highlight.js/")) return { registerLanguage() {} }
    return {}
  } })
  const model = (id, runtime) => ({ id, runtime_id: runtime, family_key: id, enabled: true, capabilities: ["chat"], display_name: id, model_key: id })
  const models = [model("gpt", "foundry"), model("claude", "anthropic")]
  const registry = {
    gateways: [{ id: "gateway", enabled: true, base_url: "https://gateway.example.test" }],
    runtimes: [{ id: "foundry", brand_key: "microsoft_foundry", config: {} }, { id: "anthropic", brand_key: "anthropic", config: {} }],
    apim_target_topology: { items: [{ target: { gateway_profile_id: "gateway" }, published_models_available: true, published_models: models.map(({ id }) => ({ id })) }] },
  }
  const render = (available, operation) => {
    states.length = 0
    if (operation) states[1] = operation
    cursor = 0
    const tree = exports.ApplicationClientQuickstart({ registry, models: available, application: {
      gateway_profile_id: "gateway", status: "active", model_policy_configured: false, allowed_model_ids: [],
      subscriptions: [{ state: "active", scope_exists: true }],
    } })
    const selects = []
    const visit = node => {
      if (!node || typeof node !== "object") return
      if (node.type === "Select") selects.push(node.props)
      ;[node.props?.children].flat(Infinity).forEach(visit)
    }
    visit(tree)
    const [modelSelect, operationSelect] = selects
    return { operation: operationSelect.value, operations: operationSelect.items.map(item => item.value), models: modelSelect.items.map(item => item.value) }
  }

  assert.deepEqual(render([models[0]]).operations, ["models", "chat_completions", "responses", "responses_compact"])
  assert.deepEqual(render([models[1]]), { operation: "anthropic_messages", operations: ["models", "anthropic_messages", "anthropic_count_tokens"], models: ["claude"] })
  assert.deepEqual(render(models, "anthropic_count_tokens").models, ["claude"])
  assert.deepEqual(render(models, "responses").models, ["gpt"])
})