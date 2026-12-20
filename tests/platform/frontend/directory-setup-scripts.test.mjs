import assert from "node:assert/strict"
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { spawnSync } from "node:child_process"
import test from "node:test"
import { directorySetupScript } from "../../../frontend/src/lib/directory-setup-scripts.ts"

const clouds = {
  public: ["AzureCloud", "https://graph.microsoft.com", "Global"],
  usgov: ["AzureUSGovernment", "https://graph.microsoft.us", "USGov"],
  china: ["AzureChinaCloud", "https://microsoftgraph.chinacloudapi.cn", "China"],
}
const fakeAzure = `#!/usr/bin/env node
const fs = require("node:fs")
const args = process.argv.slice(2)
const statePath = process.env.FAKE_AZ_STATE
const state = JSON.parse(fs.readFileSync(statePath, "utf8"))
const argument = name => args[args.indexOf(name) + 1]
let result
if (args[0] === "cloud" && args[1] === "set") {
  state.cloud = argument("--name")
} else if (args[0] === "login") {
  if (argument("--tenant") !== "tenant-test" || !args.includes("--allow-no-subscriptions")) throw Error("Wrong tenant")
  state.loggedIn = true
} else if (args.slice(0, 3).join(" ") === "ad sp show") {
  if (state.cloud !== state.expectedCloud || !state.loggedIn || argument("--id") !== "00000003-0000-0000-c000-000000000000") throw Error("Wrong Graph principal")
  result = { id: "graph-resource", appRoles: [
    { id: "delegated-user-role", value: "User.Read.All", allowedMemberTypes: ["User"] },
    { id: "user-role", value: "User.Read.All", allowedMemberTypes: ["Application"] },
    { id: "group-role", value: "GroupMember.Read.All", allowedMemberTypes: ["Application"] },
    { id: "broad-role", value: "Directory.ReadWrite.All", allowedMemberTypes: ["Application"] },
  ] }
} else if (args[0] === "rest") {
  const url = new URL(argument("--url"))
  if (url.origin !== state.expectedOrigin) throw Error("Wrong Graph cloud")
  const match = url.pathname.match(/^\\/v1\\.0\\/servicePrincipals\\/(api-test|publisher-test)\\/appRoleAssignments$/)
  if (!match) throw Error("Unexpected Graph operation")
  const principalId = match[1]
  if (argument("--method") === "GET") {
    if (state.deny) {
      console.error("Graph permission denied")
      process.exit(7)
    }
    state.reads.push(url.href)
    result = principalId === "api-test" && !url.search
      ? { value: [{ resourceId: "other-resource", appRoleId: "user-role" }], "@odata.nextLink": url.href + "?page=2" }
      : { value: principalId === "api-test" ? [{ resourceId: "graph-resource", appRoleId: "user-role" }] : [] }
  } else if (argument("--method") === "POST") {
    const body = JSON.parse(argument("--body"))
    if (body.principalId !== principalId || body.resourceId !== "graph-resource" || !["user-role", "group-role"].includes(body.appRoleId)) throw Error("Unexpected permission assignment")
    state.writes.push(body)
    result = { id: "assignment-" + state.writes.length, ...body }
  } else throw Error("Unexpected method")
} else throw Error("Unexpected Azure command")
fs.writeFileSync(statePath, JSON.stringify(state))
if (argument("--output") === "json") console.log(JSON.stringify(result))
`

function executeScript(language, cloud, scope, deny = false) {
  const root = mkdtempSync(join(tmpdir(), "directory-setup-"))
  try {
    const statePath = join(root, "state.json")
    writeFileSync(join(root, "az"), fakeAzure, { mode: 0o700 })
    writeFileSync(statePath, JSON.stringify({
      expectedCloud: clouds[cloud][0], expectedOrigin: clouds[cloud][1],
      reads: [], writes: [], deny,
    }))
    const script = directorySetupScript(language, cloud, scope)
      .replaceAll("<TENANT_ID>", "tenant-test")
      .replaceAll("<API_OBJECT_ID>", "api-test")
      .replaceAll("<PUBLISHER_OBJECT_ID>", "publisher-test")
    const execution = spawnSync(
      language === "bash" ? "bash" : "python",
      ["-c", script],
      { encoding: "utf8", timeout: 15_000, env: { ...process.env, PATH: root + ":" + process.env.PATH, FAKE_AZ_STATE: statePath } },
    )
    assert.ifError(execution.error)
    return { execution, state: JSON.parse(readFileSync(statePath, "utf8")) }
  } finally {
    rmSync(root, { recursive: true })
  }
}

test("CLI scripts preserve cloud, tenant, minimal permissions and both identities without duplicating paginated grants", () => {
  for (const language of ["bash", "python"]) {
    for (const cloud of Object.keys(clouds)) {
      for (const scope of ["all_users", "selected_groups"]) {
        const { execution, state } = executeScript(language, cloud, scope)
        assert.equal(execution.status, 0, `${language}/${cloud}/${scope}: ${execution.stderr}`)
        assert.ok(state.reads.some(url => url.endsWith("?page=2")))
        assert.deepEqual(state.writes, scope === "all_users"
          ? [{ principalId: "publisher-test", resourceId: "graph-resource", appRoleId: "user-role" }]
          : [
            { principalId: "api-test", resourceId: "graph-resource", appRoleId: "group-role" },
            { principalId: "publisher-test", resourceId: "graph-resource", appRoleId: "user-role" },
            { principalId: "publisher-test", resourceId: "graph-resource", appRoleId: "group-role" },
          ])
      }
    }
  }
})

test("CLI scripts stop on a denied Graph read without attempting a grant", () => {
  for (const language of ["bash", "python"]) {
    const { execution, state } = executeScript(language, "public", "selected_groups", true)
    assert.notEqual(execution.status, 0)
    assert.match(execution.stderr, /Graph permission denied/)
    assert.deepEqual(state.writes, [])
  }
})

test("PowerShell retains the selected environment, scope and full assignment read", () => {
  for (const cloud of Object.keys(clouds)) {
    for (const scope of ["all_users", "selected_groups"]) {
      const script = directorySetupScript("powershell", cloud, scope)
      assert.ok(script.includes(`Connect-MgGraph -Environment ${clouds[cloud][2]} -TenantId '<TENANT_ID>'`))
      assert.equal(script.includes("'GroupMember.Read.All'"), scope === "selected_groups")
      assert.match(script, /Get-MgServicePrincipalAppRoleAssignment -ServicePrincipalId \$identityId -All/)
    }
  }
})
