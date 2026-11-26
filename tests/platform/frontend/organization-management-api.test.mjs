import assert from "node:assert/strict"
import { createRequire } from "node:module"
import test from "node:test"
import { fileURLToPath, pathToFileURL } from "node:url"
import { runInNewContext } from "node:vm"

const frontendRequire = createRequire(new URL("../../../frontend/package.json", import.meta.url))
const { rolldown } = await import(pathToFileURL(frontendRequire.resolve("rolldown")).href)
const entry = fileURLToPath(new URL("../../../frontend/src/data-sources/apim/api/organization-management.ts", import.meta.url))
const bundle = await rolldown({ input: entry, external: id => id !== entry, treeshake: false })
let compiled
try { compiled = (await bundle.generate({ format: "cjs" })).output[0].code }
finally { await bundle.close() }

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