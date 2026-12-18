import assert from "node:assert/strict"
import { createRequire } from "node:module"
import test from "node:test"
import { fileURLToPath, pathToFileURL } from "node:url"
import vm from "node:vm"

const require = createRequire(new URL("../../../frontend/package.json", import.meta.url))
const { rolldown } = await import(pathToFileURL(require.resolve("rolldown")).href)

async function compile(path) {
  const entry = fileURLToPath(new URL(`../../../frontend/src/${path}`, import.meta.url))
  const bundle = await rolldown({ input: entry, external: id => id !== entry, treeshake: false,
    transform: { jsx: { runtime: "automatic" }, define: { "import.meta.env.VITE_API_BASE_URL": '""' } },
  })
  try { return (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
}
const clientCode = await compile("api/client.ts")
const pageCode = await compile("pages/client-authorization-page.tsx")

function load(code, require, globals = {}) {
  const exports = {}
  const module = { exports }
  vm.runInNewContext(code, { exports, module, require, AbortController, Error, ...globals })
  return module.exports
}

function render(purpose, { fail = false, decisionStatus = 422, state = "pending", reauthRequired = false, verificationStatus, initialStates = [] } = {}) {
  const calls = [], states = [], removed = [], signedOut = []
  const client = load(clientCode, null, {
    fetch: async (url, init) => {
      calls.push({ url, init })
      // Match the browser's string-body default, which FastAPI does not parse as JSON.
      const contentType = new Headers(init.headers).get("content-type") ?? "text/plain;charset=UTF-8"
      return contentType === "application/json" && !fail
        ? Response.json({ status: "approved" })
        : Response.json({ detail: "Invalid authorization request body" }, { status: decisionStatus })
    },
  })
  const selected = { application_id: "app-1", subscription_id: "sub-1", gateway_id: "gateway-1", gateway_name: "APIM", models: [{ id: "model-1" }] }
  const jsx = (type, props) => ({ type, props })
  const page = load(pageCode, name => {
    if (name === "react") return {
      useEffect: () => {}, useRef: value => ({ current: value }),
      useState: value => {
        const index = states.length; states.push(initialStates[index] ?? value)
        return [states[index], next => { states[index] = next }]
      },
    }
    if (name === "react/jsx-runtime") return { jsx, jsxs: jsx, Fragment: "fragment" }
    if (name === "@tanstack/react-query") return { useQuery: () => ({
      data: { purpose, state, subscription: selected, reauth_required: reauthRequired },
      isError: verificationStatus !== undefined,
      error: verificationStatus === undefined ? undefined
        : new client.ApiError(verificationStatus, "Authorization expired or belongs to another user"),
      refetch: () => {},
    }) }
    if (name === "../api/client") return client
    if (name === "../providers/auth-provider") return { useAuth: () => ({
      user: { id: "user-1" }, signOut: async () => signedOut.push(true),
    }) }
    if (name === "../components/ui/button") return { Button: "button" }
    if (name === "lucide-react") return { ShieldCheck: "icon" }
    throw new Error(`Unexpected import ${name}`)
  }, { sessionStorage: { removeItem: key => removed.push(key) } })
  const nodes = []
  function visit(node) {
    if (Array.isArray(node)) { node.forEach(visit); return }
    if (!node || typeof node !== "object") return
    nodes.push(node); visit(node.props?.children)
  }
  visit(page.ClientAuthorizationPage({ code: "ABCD-EFGH" }))
  return { calls, states, removed, selected, nodes, signedOut }
}

for (const purpose of ["login", "import", "reauth"]) {
  for (const approve of [true, false]) {
    test(`${purpose} ${approve ? "approval" : "denial"} sends JSON through the actual request client`, async () => {
      const view = render(purpose)
      if (approve) {
        let prevented = false
        view.nodes.find(node => node.type === "form").props.onSubmit({ preventDefault: () => { prevented = true } })
        assert.equal(prevented, true)
      } else {
        view.nodes.find(node => node.type === "button" && node.props.type === "button").props.onClick()
      }
      await new Promise(resolve => setImmediate(resolve))
      assert.equal(view.calls.length, 1)
      const { url, init } = view.calls[0]
      assert.equal(url, "/api/v1/client-auth/decision")
      assert.equal(init.method, "POST")
      assert.equal(new Headers(init.headers).get("content-type"), "application/json")
      assert.equal(init.credentials, "include")
      assert.equal(init.cache, "no-store")
      assert.equal(init.signal.aborted, false)
      assert.deepEqual(JSON.parse(init.body), {
        user_code: "ABCD-EFGH", approve,
      })
      assert.equal(view.states[0], false)
      assert.equal(view.states[1], approve
        ? "验证已完成，请回到客户端。插件将自动接收结果。"
        : "已拒绝授权，原有有效配置不变。")
      assert.equal(view.states[2], "")
      assert.equal(view.nodes.filter(node => node.type === "select").length, 0)
      assert.deepEqual(view.removed, ["turnstile-client-authorization"])
    })
  }
}

test("pending and processed authorization instructions use generic client wording", () => {
  const pending = render("login")
  assert.ok(pending.nodes.some(node => node.type === "p"
    && node.props.children === "只确认你本人刚从客户端发起的请求。"))
  const processed = render("login", { state: "approved" })
  assert.ok(processed.nodes.some(node => node.props.role === "status"
    && node.props.children === "这次申请已处理，请回到客户端或重新发起验证。"))
  assert.equal(processed.nodes.some(node => node.type === "form"), false)
})

test("a failed decision retains the pending authorization and reports an error", async () => {
  const view = render("login", { fail: true })
  view.nodes.find(node => node.type === "form").props.onSubmit({ preventDefault: () => {} })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(view.states[0], false)
  assert.equal(view.states[1], "")
  assert.match(view.states[2], /API 422/)
  assert.deepEqual(view.removed, [])
})

test("reauthentication requires fresh login and exposes the login action without approving", async () => {
  const view = render("reauth", { reauthRequired: true })
  assert.equal(view.nodes.some(node => node.type === "form"), false)
  const action = view.nodes.find(node => node.type === "button"
    && node.props.children === "重新验证平台登录")
  assert.ok(action)
  await action.props.onClick()
  assert.deepEqual(view.signedOut, [true])
  assert.deepEqual(view.calls, [])
  assert.deepEqual(view.removed, [])
})

test("expired verification directs the user to a new client authorization instead of retrying the old code", () => {
  const view = render("reauth", { verificationStatus: 404 })
  assert.equal(view.nodes.some(node => node.type === "form"), false)
  assert.ok(view.nodes.some(node => node.type === "p" && typeof node.props.children === "string"
    && node.props.children.includes("回到客户端") && node.props.children.includes("重新登录")))
  assert.equal(view.nodes.some(node => node.type === "button" && node.props.children === "重试"), false)
  assert.deepEqual(view.calls, [])
  const outage = render("reauth", { verificationStatus: 503 })
  assert.ok(outage.nodes.some(node => node.type === "button" && node.props.children === "重试"))
})

test("expired verification instruction has all supported language translations", async () => {
  const view = render("reauth", { verificationStatus: 404 })
  const message = view.nodes.find(node => node.type === "p"
    && typeof node.props.children === "string" && node.props.children.includes("回到客户端")).props.children
  for (const [locale, exported] of [["en", "ENGLISH_CORE_PHRASES"], ["ja", "JAPANESE_CORE_PHRASES"], ["ko", "KOREAN_CORE_PHRASES"]]) {
    const catalog = load(await compile(`locales/${locale}/phrases-core.ts`), null)[exported]
    assert.ok(catalog[message])
    assert.notEqual(catalog[message], message)
  }
})

for (const approve of [true, false])
test(`verification expiring during ${approve ? "approval" : "denial"} removes the old form and offers new authorization`, async () => {
  const view = render("reauth", { fail: true, decisionStatus: 404 })
  if (approve) view.nodes.find(node => node.type === "form").props.onSubmit({ preventDefault: () => {} })
  else view.nodes.find(node => node.type === "button" && node.props.type === "button").props.onClick()
  await new Promise(setImmediate)
  assert.equal(view.calls.length, 1)
  assert.equal(view.states[1], "")
  const completed = render("reauth", { initialStates: view.states })
  assert.equal(completed.nodes.some(node => node.type === "form"), false)
  assert.ok(completed.nodes.some(node => node.type === "p" && typeof node.props.children === "string"
    && node.props.children.includes("回到客户端") && node.props.children.includes("重新登录")))
  assert.deepEqual(view.removed, [])
})

test("temporary decision failure keeps the pending form available for a valid retry", async () => {
  const view = render("reauth", { fail: true, decisionStatus: 503 })
  view.nodes.find(node => node.type === "form").props.onSubmit({ preventDefault: () => {} })
  await new Promise(setImmediate)
  const completed = render("reauth", { initialStates: view.states })
  assert.equal(completed.nodes.some(node => node.type === "form"), true)
  assert.match(view.states[2], /API 503/)
  assert.deepEqual(view.removed, [])
})
