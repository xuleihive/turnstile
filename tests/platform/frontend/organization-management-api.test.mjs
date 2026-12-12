import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createRequire } from "node:module"
import test from "node:test"
import { fileURLToPath, pathToFileURL } from "node:url"
import { runInNewContext } from "node:vm"

const frontendRequire = createRequire(new URL("../../../frontend/package.json", import.meta.url))
const { rolldown } = await import(pathToFileURL(frontendRequire.resolve("rolldown")).href)

test("sync review applies deferred department rows without bypassing blocking conflicts", async () => {
  const source = readFileSync(new URL("../../../frontend/src/pages/directory-sync-panel.tsx", import.meta.url), "utf8")
  const { parse } = await import(pathToFileURL(frontendRequire.resolve("rolldown/utils")).href)
  const { program } = await parse("directory-sync-panel.tsx", source)
  const declarations = program.body.filter(node =>
    node.type === "FunctionDeclaration" && node.id.name === "SyncReview"
    || node.type === "VariableDeclaration" && ["jobNames", "decisionNames", "conflictNames", "syncColumnMinWidths"].includes(node.declarations[0].id.name))
  const input = "\0sync-review.tsx"
  const bundle = await rolldown({
    input, external: name => name === "react/jsx-runtime",
    transform: { jsx: { runtime: "automatic" } },
    plugins: [{
      name: "actual-sync-review",
      resolveId: name => name === input ? input : null,
      load: name => name === input
        ? declarations.map(node => source.slice(node.start, node.end)).join("\n") + "\nexport { SyncReview }"
        : null,
    }],
  })
  let code
  try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
  for (const [summary, status, allowed] of [
    [{ conflicts: 1, deferred_conflicts: 1, blocking_conflicts: 0 }, "awaiting_review", true],
    [{ conflicts: 2, deferred_conflicts: 1, blocking_conflicts: 1 }, "awaiting_review", false],
    [{ conflicts: 1 }, "awaiting_review", false],
    [{ conflicts: 1, deferred_conflicts: 1, blocking_conflicts: 0, missing: 1 }, "awaiting_review", false],
    [{ conflicts: 1, deferred_conflicts: 1, blocking_conflicts: 0 }, "succeeded", false],
    [{ conflicts: 1, skipped_conflicts: 1, blocking_conflicts: 0 }, "awaiting_review", true],
    [{ conflicts: 1, skipped_conflicts: 1, blocking_conflicts: 0 }, "succeeded", false],
  ]) {
    const calls = [], module = { exports: {} }
    const components = Object.fromEntries(["Alert", "AlertDescription", "Button", "Badge",
      "ResizableTable", "Empty", "EmptyTitle", "ChevronLeft", "ChevronRight", "FieldGroup",
      "Checkbox", "Check", "X"].map(name => [name, name]))
    runInNewContext(code, {
      ...components, module, exports: module.exports,
      require: name => { assert.equal(name, "react/jsx-runtime"); return frontendRequire(name) },
      useState: initial => [initial, () => {}],
      useQuery: () => ({ data: { items: [], total: 0 }, isPending: false }),
      useMutation: options => ({ isPending: false, mutate: action => options.mutationFn(action) }),
      directoryApi: { applySync: (...args) => { calls.push(args) } },
    })
    const tree = module.exports.SyncReview({
      connection: {}, job: { id: "job", status, summary }, capabilities: { directory_version: 7 },
      units: [], onSaved() {},
    })
    const nodes = value => Array.isArray(value) ? value.flatMap(nodes)
      : value && typeof value === "object" ? [value, ...nodes(value.props?.children)] : []
    const elements = nodes(tree)
    const apply = elements.find(node => node.type === "Button" && node.props.onClick
      && node.props.children?.at?.(-1) === "应用已审核差异")
    if (status === "succeeded") assert.equal(apply, undefined)
    else {
      assert.equal(apply.props.disabled, !allowed)
      if (allowed) apply.props.onClick()
    }
    assert.deepEqual(calls, allowed ? [["job", 7, false, false]] : [])
    assert.equal(elements.some(node => node.type === "AlertDescription"
      && node.props.children.includes("主计费部门冲突")), Boolean(summary.deferred_conflicts))
    assert.equal(elements.some(node => node.type === "AlertDescription"
      && node.props.children.includes("跳过不代表身份冲突已解决")), Boolean(summary.skipped_conflicts))
  }
})

test("password invitations exclude Entra personnel before batch selection", async () => {
  const source = readFileSync(new URL("../../../frontend/src/pages/user-invitation-dialog.tsx", import.meta.url), "utf8")
  const { parse } = await import(pathToFileURL(frontendRequire.resolve("rolldown/utils")).href)
  const { program } = await parse("user-invitation-dialog.tsx", source)
  const declaration = program.body.find(node =>
    node.type === "ExportNamedDeclaration" && node.declaration?.id?.name === "canInvitePerson")
  assert.ok(declaration)
  const entry = "\0invitation-eligibility.ts"
  const bundle = await rolldown({
    input: entry,
    plugins: [{
      name: "actual-invitation-eligibility",
      resolveId: name => name === entry ? entry : null,
      load: name => name === entry ? source.slice(declaration.start, declaration.end) : null,
    }],
  })
  let code
  try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
  const module = { exports: {} }
  runInNewContext(code, { module, exports: module.exports })
  const local = {
    app_user_id: null, status: "active", manual_disabled: false,
    source_disabled: false, externally_managed: false, department_id: "department-one",
  }
  assert.equal(module.exports.canInvitePerson(local), true)
  assert.equal(module.exports.canInvitePerson({
    ...local, externally_managed: true, account_link_state: "awaiting_sign_in",
  }), false)
  assert.equal(module.exports.canInvitePerson({
    ...local, externally_managed: true, account_link_state: "unlinked",
  }), false)
})

test("account caption uses the server's automatic-link state and keeps old-backend fallback honest", async () => {
  const source = readFileSync(new URL("../../../frontend/src/pages/organization-management-page.tsx", import.meta.url), "utf8")
  const { parse } = await import(pathToFileURL(frontendRequire.resolve("rolldown/utils")).href)
  const { program } = await parse("organization-management-page.tsx", source)
  let accountCell
  const visit = node => {
    if (!node || typeof node !== "object") return
    if (node.type === "JSXElement" && node.openingElement.name.name === "td"
      && source.slice(node.start, node.end).includes("person.account_email")) accountCell = node
    for (const value of Object.values(node)) {
      if (Array.isArray(value)) value.forEach(visit)
      else if (value && typeof value === "object") visit(value)
    }
  }
  visit(program)
  assert.ok(accountCell)
  const input = "\0account-cell.tsx"
  const bundle = await rolldown({
    input, external: name => name === "react/jsx-runtime",
    transform: { jsx: { runtime: "automatic" } },
    plugins: [{
      name: "actual-account-cell",
      resolveId: name => name === input ? input : null,
      load: name => name === input
        ? `export function AccountCell({person}) { return ${source.slice(accountCell.start, accountCell.end)} }`
        : null,
    }],
  })
  let code
  try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
  const module = { exports: {} }
  runInNewContext(code, {
    module, exports: module.exports,
    require: name => { assert.equal(name, "react/jsx-runtime"); return frontendRequire(name) },
  })
  const { renderToStaticMarkup } = frontendRequire("react-dom/server")
  for (const [person, label] of [
    [{ app_user_id: null, account_link_state: "awaiting_sign_in" }, "等待 Microsoft 登录"],
    [{ app_user_id: null, account_link_state: "unlinked" }, "未关联"],
    [{ app_user_id: null }, "未关联"],
    [{ app_user_id: null, registration_status: "pending", account_link_state: "awaiting_sign_in" }, "待注册"],
    [{ app_user_id: null, registration_status: "pending", invitation_mail_status: "failed" }, "待注册"],
    [{ app_user_id: null, registration_status: "pending", invitation_mail_status: "pending" }, "待注册"],
    [{ app_user_id: null, registration_status: "pending", invitation_mail_status: "sent" }, "待注册"],
    [{ app_user_id: "account", account_email: "employee@example.com", account_enabled: true }, "已启用"],
    [{ app_user_id: "account", account_enabled: true, registration_status: "pending", invitation_mail_status: "failed" }, "已启用"],
    [{ app_user_id: "account", account_email: "employee@example.com", account_enabled: false }, "已停用"],
  ]) {
    const html = renderToStaticMarkup(module.exports.AccountCell({ person }))
    assert.ok(html.includes(`>${label}</small>`))
    assert.equal(html.includes("无需管理员逐个操作"), person.account_link_state === "awaiting_sign_in")
    assert.equal(html.includes("发送未确认"), person.invitation_mail_status === "failed" && !person.app_user_id)
    assert.equal(html.includes("发送待确认"), person.invitation_mail_status === "pending" && !person.app_user_id)
    assert.equal(html.includes("邀请已发送"), person.invitation_mail_status === "sent" && !person.app_user_id)
  }
})
const entry = fileURLToPath(new URL("../../../frontend/src/data-sources/apim/api/organization-management.ts", import.meta.url))
const bundle = await rolldown({ input: entry, external: id => id !== entry, treeshake: false })
let compiled
try { compiled = (await bundle.generate({ format: "cjs" })).output[0].code }
finally { await bundle.close() }

function directoryModule(fetch) {
  const module = { exports: {} }
  runInNewContext(compiled, {
    module, exports: module.exports, fetch,
    require: name => {
      assert.equal(name, "../../../api/client")
      return {
        apiUrl: path => path,
        ApiError: class extends Error {
          constructor(status, message) { super(message); this.status = status }
        },
      }
    },
  })
  return module.exports
}

test("invitation selection and partial failures stay explicit without changing employee grants", async () => {
  const ids = Object.freeze(["person-one", "person-two"])
  const outcomes = Object.freeze([
    { person_id: ids[0], email: "one@example.com", status: "sent", detail: null },
    { person_id: ids[1], email: null, status: "failed", detail: "Already registered" },
  ])
  const calls = []
  const api = directoryModule(async (url, init) => {
    calls.push({ url, ...init, body: JSON.parse(init.body) })
    return { ok: true, status: 200, json: async () => outcomes }
  })
  assert.equal(await api.directoryApi.invitePeople(ids, "zh-CN"), outcomes)
  assert.equal(calls.length, 1)
  assert.equal(calls[0].url, "/api/v1/organization-management/invitations")
  assert.equal(calls[0].credentials, "include")
  assert.deepEqual(calls[0].body, { person_ids: [...ids], locale: "zh-CN" })
})

async function mappingRequest(items) {
  const calls = []
  const module = { exports: {} }
  runInNewContext(compiled, {
    module, exports: module.exports,
    require: name => {
      assert.equal(name, "../../../api/client")
      return { apiUrl: path => path }
    },
    fetch: async (url, init) => {
      calls.push({ url, ...init, body: JSON.parse(init.body) })
      return { ok: true, status: 200, json: async () => ({ revision: 9 }) }
    },
  })
  await module.exports.directoryApi.setMappings("connection-1", items, 8)
  assert.equal(calls.length, 1)
  return calls[0]
}

test("new group mappings preserve all writable fields and the expected revision", async () => {
  const mapping = { group_id: "group-1", unit_id: "department-1", membership_mode: "direct", enabled: true }
  const request = await mappingRequest([mapping])
  assert.equal(request.url, "/api/v1/organization-management/connections/connection-1/group-mappings")
  assert.equal(request.method, "PUT")
  assert.equal(request.credentials, "include")
  assert.equal(request.headers["Content-Type"], "application/json")
  assert.deepEqual(request.body, { items: [mapping], expected_revision: 8 })
})

test("updating readback mappings excludes server fields without changing the source", async () => {
  const existing = Object.freeze({
    id: "mapping-1", connection_id: "connection-1", revision: 1,
    group_id: "group-1", unit_id: "department-1", membership_mode: "direct", enabled: true,
    unit_name: "Product", kind: "department",
  })
  const added = Object.freeze({ group_id: "group-2", unit_id: "team-1", membership_mode: "transitive", enabled: false })
  const items = Object.freeze([existing, added])
  const before = JSON.stringify(items)
  const request = await mappingRequest(items)
  assert.deepEqual(request.body, {
    items: [
      { group_id: "group-1", unit_id: "department-1", membership_mode: "direct", enabled: true },
      { group_id: "group-2", unit_id: "team-1", membership_mode: "transitive", enabled: false },
    ],
    expected_revision: 8,
  })
  assert.equal(JSON.stringify(items), before)
})

test("removing all mappings keeps the empty replacement and revision guard", async () => {
  const request = await mappingRequest([])
  assert.deepEqual(request.body, { items: [], expected_revision: 8 })
})

const creationKeys = {
  organizationKey: "7f13495b-c379-4cc3-8d0c-1b54ec5328c4", connectionKey: "create-connection-1",
}
const organization = {
  id: "organization-new", name: "UI Organization", code: creationKeys.organizationKey,
  description: "", contact_email: null, status: "active", revision: 1,
}
const organizationDraft = {
  name: organization.name,
  description: "", contact_email: null, status: "active",
}
const capabilities = { deployment_cloud: "public", managed_identity_tenant_id: "tenant-1" }
function response(value, status = 200) {
  return { ok: status < 400, status, json: async () => value }
}

test("manual creation generates a code without user input and saves only the organization", async () => {
  const calls = []
  const api = directoryModule(async (url, init) => {
    calls.push({ url, ...init })
    return response(organization)
  })
  let created
  await api.createOrganizationWithConnection({
    value: organizationDraft, ...creationKeys, connection: null,
    onCreated: value => { created = value },
  })
  assert.equal(created.id, organization.id)
  assert.equal(calls.length, 1)
  assert.equal(calls[0].url, "/api/v1/organization-management/organizations")
  assert.equal(calls[0].headers["Idempotency-Key"], creationKeys.organizationKey)
  assert.deepEqual(JSON.parse(calls[0].body), { ...organizationDraft, code: creationKeys.organizationKey })
})

test("first-time Entra creation uses source departments without predefined units or group mappings", async () => {
  const calls = []
  let created
  const api = directoryModule(async (url, init) => {
    calls.push({ url, ...init })
    if (calls.length === 2) assert.equal(created.id, organization.id)
    return response(calls.length === 1 ? organization : { id: "connection-new" })
  })
  const draft = { ...api.directoryConnectionDraft(capabilities), name: "Organization Directory" }
  await api.createOrganizationWithConnection({
    value: organizationDraft, ...creationKeys, connection: draft,
    onCreated: value => { created = value },
  })
  assert.equal(calls.length, 2)
  assert.deepEqual(JSON.parse(calls[0].body), { ...organizationDraft, code: creationKeys.organizationKey })
  assert.equal(calls[1].url, "/api/v1/organization-management/connections")
  assert.equal(calls[1].headers["Idempotency-Key"], creationKeys.connectionKey)
  assert.deepEqual(JSON.parse(calls[1].body), {
    organization_id: organization.id, name: draft.name, cloud: "public",
    tenant_id: "tenant-1", authentication_mode: "managed_identity", client_id: null,
    credential_ref: null, scope: "all_users", default_department_id: null,
    include_guests: false, enabled: false, sync_interval_minutes: 60,
  })
})

test("editing an existing selected-group connection preserves its scope and target settings", () => {
  const api = directoryModule(() => { throw new Error("No request expected") })
  const existing = {
    id: "connection-existing", name: "Scoped directory",
    cloud: "public", tenant_id: "tenant-1", authentication_mode: "managed_identity",
    scope: "selected_groups", default_department_id: null,
    include_guests: true, sync_interval_minutes: 120, revision: 4,
  }
  const draft = api.directoryConnectionDraft(capabilities, existing)
  const value = api.directoryConnectionWrite(organization.id, draft, existing)
  assert.equal(value.scope, "selected_groups")
  assert.equal(value.default_department_id, null)
  assert.equal(value.include_guests, true)
  assert.equal(value.sync_interval_minutes, 120)
  assert.equal(value.expected_revision, 4)
})

test("a failed connection retries only that connection with the retained organization and key", async () => {
  const calls = []
  const api = directoryModule(async (url, init) => {
    calls.push({ url, ...init })
    if (calls.length === 2) return response({ detail: "Connection unavailable" }, 503)
    return response(calls.length === 1 ? organization : { id: "connection-new" })
  })
  const draft = { ...api.directoryConnectionDraft(capabilities), name: "Directory" }
  let created
  const args = {
    value: organizationDraft, ...creationKeys, connection: draft,
    onCreated: value => { created = value },
  }
  await assert.rejects(api.createOrganizationWithConnection(args), /Connection unavailable/)
  assert.equal(created.id, organization.id)
  await api.createOrganizationWithConnection({ ...args, createdOrganization: created })
  assert.equal(calls.length, 3)
  assert.equal(calls.filter(call => call.url.endsWith("/organizations")).length, 1)
  assert.equal(calls[2].headers["Idempotency-Key"], calls[1].headers["Idempotency-Key"])
  assert.deepEqual(JSON.parse(calls[2].body), JSON.parse(calls[1].body))
})

test("a failed organization does not create a connection or report a saved organization", async () => {
  const calls = []
  const api = directoryModule(async (url, init) => {
    calls.push({ url, ...init })
    return response({ detail: "Organization unavailable" }, 503)
  })
  let created
  await assert.rejects(api.createOrganizationWithConnection({
    value: organizationDraft, ...creationKeys,
    connection: api.directoryConnectionDraft(capabilities),
    onCreated: value => { created = value },
  }), /Organization unavailable/)
  assert.equal(created, undefined)
  assert.equal(calls.length, 1)
})

test("a failed organization retries with the same generated code and idempotency key", async () => {
  const calls = []
  const api = directoryModule(async (url, init) => {
    calls.push({ url, ...init })
    return calls.length === 1
      ? response({ detail: "Organization unavailable" }, 503)
      : response(organization)
  })
  let created
  const args = {
    value: organizationDraft, ...creationKeys, connection: null,
    onCreated: value => { created = value },
  }
  await assert.rejects(api.createOrganizationWithConnection(args), /Organization unavailable/)
  assert.equal(created, undefined)
  await api.createOrganizationWithConnection(args)
  assert.equal(created.id, organization.id)
  assert.equal(calls.length, 2)
  assert.equal(JSON.parse(calls[0].body).code, creationKeys.organizationKey)
  assert.deepEqual(JSON.parse(calls[1].body), JSON.parse(calls[0].body))
  assert.equal(calls[1].headers["Idempotency-Key"], calls[0].headers["Idempotency-Key"])
})

test("editing a Key Vault connection without a new URI preserves its credential reference", () => {
  const api = directoryModule(() => { throw new Error("No request expected") })
  const existing = {
    ...api.directoryConnectionDraft(capabilities), id: "connection-1",
    organization_id: organization.id, authentication_mode: "key_vault_secret",
    client_id: "client-1", credential_configured: true, revision: 7,
  }
  const draft = api.directoryConnectionDraft(capabilities, existing)
  const value = api.directoryConnectionWrite(organization.id, draft, existing)
  assert.equal(Object.hasOwn(value, "credential_ref"), false)
  assert.equal(value.client_id, "client-1")
  assert.equal(value.expected_revision, 7)
  assert.equal(value.enabled, false)
})