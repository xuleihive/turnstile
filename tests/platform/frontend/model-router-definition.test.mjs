// Isolated Router definition normalization tests. No browser, API or database.
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { createRequire, stripTypeScriptTypes } from "node:module"
import { resolve } from "node:path"
import test from "node:test"
import { runInNewContext } from "node:vm"

import {
  copyName,
  createRouterEdge,
  createRouterNode,
  normalizeRouterDefinition,
  publishedRoutersUsingModel,
} from "../../../frontend/src/components/model-router/router-definition.ts"
import {
  ROUTER_CONDITION_FIELDS,
  changeRouterConditionField,
  changeRouterConditionOperator,
  changeRouterConditionValue,
  routerConditionIssue,
  validateRouterConditions,
} from "../../../frontend/src/components/model-router/router-condition.ts"

async function routerSelectionHarness(url) {
  const frontendRequire = createRequire(resolve("frontend/package.json"))
  const { parse } = await import(frontendRequire.resolve("rolldown/utils"))
  const source = readFileSync("frontend/src/pages/model-router-page.tsx", "utf8")
  const { program } = await parse("model-router-page.tsx", source)
  const page = program.body.find(node => node.declaration?.id?.name === "ModelRouterPage").declaration
  const effect = page.body.body.find(node => node.expression?.callee?.name === "useEffect"
    && node.expression.arguments[1]?.elements.some(dependency => dependency.name === "routerItems")).expression
  const helpers = ["routerIdFromUrl", "writeRouterUrl"].map(name => {
    const node = program.body.find(node => node.type === "FunctionDeclaration" && node.id.name === name)
    assert.ok(node, name)
    return source.slice(node.start, node.end)
  }).join("\n")
  const location = { href: url }
  const writes = []
  const replace = (_state, _title, path) => {
    location.href = new URL(path, location.href).href
    writes.push(location.href)
  }
  const harness = runInNewContext(stripTypeScriptTypes(`
    ${helpers}
    let selectedId = routerIdFromUrl()
    let previousDependencies
    function setSelectedId(id) { selectedId = id }
    function render(routers) {
      const routerItems = routers.data?.items ?? []
      const dependencies = ${source.slice(effect.arguments[1].start, effect.arguments[1].end)}
      if (!previousDependencies || dependencies.some((value, index) => !Object.is(value, previousDependencies[index]))) {
        previousDependencies = dependencies;
        (${source.slice(effect.arguments[0].start, effect.arguments[0].end)})()
      }
      return selectedId
    }
    ({ render, selected: () => selectedId })
  `), { URL, window: { location, history: { replaceState: replace, pushState: replace } } })
  const start = source.indexOf("  const persistDraft = ")
  const end = source.indexOf("\n  const runValidation = ", start)
  assert.ok(start >= 0 && end > start)
  return {
    ...harness, location, writes,
    async save(items) {
      const saved = []
      const persist = runInNewContext(`${source.slice(start, end)}\npersistDraft`, {
        selectedRouter: items.find(item => item.id === harness.selected()),
        draft: { name: "Edited intended router" }, dirty: true,
        save: { mutateAsync: async value => { saved.push(value.id); return value } },
      })
      await persist()
      return saved
    },
  }
}

const selectionUrl = id => `http://localhost/?page=model-router&source=apim${id === null ? "" : `&router=${id}`}#canvas`
const selectionItems = [{ id: "first-router" }, { id: "intended-router" }]
const loadedRouters = items => ({ data: { items }, isSuccess: true })

test("Router selection preserves a cold non-first deep link, its save target and reload", async () => {
  const harness = await routerSelectionHarness(selectionUrl("intended-router"))
  const states = [harness.selected(), harness.render({ isSuccess: false }),
    harness.render(loadedRouters(selectionItems))]
  assert.deepEqual(states, ["intended-router", "intended-router", "intended-router"])
  assert.equal(harness.location.href, selectionUrl("intended-router"))
  assert.deepEqual(harness.writes, [])
  assert.deepEqual(await harness.save(selectionItems), ["intended-router"])

  const reload = await routerSelectionHarness(harness.location.href)
  assert.equal(reload.render({ isSuccess: false }), "intended-router")
  assert.equal(reload.render(loadedRouters(selectionItems)), "intended-router")
  assert.deepEqual(reload.writes, [])
})

for (const [label, items, expected] of [
  ["empty", [], null],
  ["missing", selectionItems, "first-router"],
]) {
  test(`Router selection resolves an ${label} list only after successful loading`, async () => {
    const harness = await routerSelectionHarness(selectionUrl("missing-router"))
    assert.equal(harness.render({ isSuccess: false }), "missing-router")
    assert.equal(harness.location.href, selectionUrl("missing-router"))
    assert.equal(harness.render(loadedRouters(items)), expected)
    assert.equal(new URL(harness.location.href).searchParams.get("router"), expected)
    assert.equal(harness.writes.length, 1)
  })
}

test("Router selection does not treat an error or the same pending empty list as successful emptiness", async () => {
  const harness = await routerSelectionHarness(selectionUrl("intended-router"))
  const items = []
  assert.equal(harness.render({ data: { items }, isSuccess: false }), "intended-router")
  assert.equal(harness.render({ data: { items }, isSuccess: false, error: new Error("list failed") }), "intended-router")
  assert.deepEqual(harness.writes, [])
  assert.equal(harness.render(loadedRouters(items)), null)
  assert.equal(new URL(harness.location.href).searchParams.get("router"), null)
  assert.equal(harness.writes.length, 1)
})

test("Router selection preserves normal default and already-loaded non-first choices", async () => {
  for (const id of [null, ""]) {
    const harness = await routerSelectionHarness(selectionUrl(id))
    assert.equal(harness.render({ isSuccess: false }), id)
    assert.equal(harness.render(loadedRouters(selectionItems)), "first-router")
    assert.equal(new URL(harness.location.href).searchParams.get("router"), "first-router")
  }
  const cached = await routerSelectionHarness(selectionUrl("intended-router"))
  assert.equal(cached.render(loadedRouters(selectionItems)), "intended-router")
  assert.deepEqual(cached.writes, [])
})

const singleBranchCondition = (label) => {
  const start = createRouterNode("start", { x: 0, y: 0 })
  const condition = createRouterNode("condition", { x: 240, y: 0 })
  const output = createRouterNode("output", { x: 480, y: 0 })
  return {
    schema_version: 2,
    presentation_version: 6,
    nodes: [start, condition, output],
    edges: [
      createRouterEdge(start.id, condition.id),
      createRouterEdge(condition.id, output.id, label),
    ],
  }
}

test("a drafted Condition with only its Match branch survives reload", () => {
  const normalized = normalizeRouterDefinition(singleBranchCondition("Match"))

  assert.deepEqual(normalized.nodes.map((node) => node.type), ["start", "condition", "output"])
  assert.deepEqual(normalized.edges.map((edge) => edge.label), ["", "Match"])
})

test("a legacy unlabeled pass-through Condition is still collapsed", () => {
  const normalized = normalizeRouterDefinition(singleBranchCondition(""))

  assert.deepEqual(normalized.nodes.map((node) => node.type), ["start", "output"])
  assert.equal(normalized.edges.length, 1)
})

test("a duplicate's prefilled name uses the reader's language", () => {
  // The name is an input value the page translator never rewrites.
  assert.equal(copyName("Unit Router", "en"), "Unit Router copy")
  assert.equal(copyName("Unit Router", "ja"), "Unit Router コピー")
  assert.equal(copyName("Unit Router", "ko"), "Unit Router 사본")
  assert.equal(copyName("Unit Router", "zh-CN"), "Unit Router 副本")
})

test("deleting a model names the published Routers that can still send to it", () => {
  const node = (fields) => ({ routing_model_id: null, candidates: [], model_configs: [], ...fields })
  const router = (name, status, fields) => ({ name, status, definition: { nodes: [node(fields)] } })
  const routers = [
    router("Candidate", "published", { candidates: [{ model_id: "m1" }] }),
    router("Strategy", "published", { model_configs: [{ model_id: "m1" }] }),
    router("Decision", "published", { routing_model_id: "m1" }),
    router("Draft", "draft", { candidates: [{ model_id: "m1" }] }),
    router("Other", "published", { candidates: [{ model_id: "m2" }] }),
  ]
  assert.deepEqual(publishedRoutersUsingModel(routers, "m1"), ["Candidate", "Strategy", "Decision"])
})

test("length input produces numbers, preserves zero and rejects invalid or empty values", () => {
  const condition = { field: "prompt_length", operator: "equals", value: null }
  for (const text of ["0", "100", "100.0", "1e3", "9007199254740991"]) {
    const edited = changeRouterConditionValue(condition, text)
    assert.equal(typeof edited.value, "number")
    assert.equal(edited.value, Number(text))
    assert.equal(routerConditionIssue(edited), null)
    assert.equal(JSON.parse(JSON.stringify(edited)).value, Number(text))
  }
  for (const text of ["", " ", "-1", "0.5", "abc", "Infinity", "NaN", "1e999"]) {
    const edited = changeRouterConditionValue(condition, text)
    assert.equal(routerConditionIssue(edited)?.code, "condition_number_invalid", text)
  }
  assert.equal(changeRouterConditionValue(condition, "").value, null)
  for (const value of [-1, 0.5, Infinity, NaN, true, null]) {
    assert.equal(routerConditionIssue({ ...condition, value })?.code, "condition_number_invalid")
  }
  const legacy = { ...condition, value: "100" }
  assert.equal(routerConditionIssue(legacy)?.code, "condition_number_legacy")
  assert.equal(legacy.value, "100")
  assert.equal(changeRouterConditionValue({ field: "task_type", operator: "equals", value: "" }, "100").value, "100")
})

test("built-in fields reject inappropriate operators and capability values", () => {
  const cases = [
    ["prompt_length", 100, ["equals", "not_equals", "greater_than", "greater_than_or_equal", "less_than", "less_than_or_equal", "exists"]],
    ["task_type", "general", ["equals", "not_equals", "contains", "matches_any", "exists"]],
    ["request_parameter", "debug", ["equals", "not_equals", "contains", "matches_any", "exists"]],
    ["user_id", "owner@example.com", ["equals", "not_equals", "exists"]],
    ["required_capability", "chat", ["equals", "not_equals", "exists"]],
  ]
  const operators = ["equals", "not_equals", "contains", "matches_any", "greater_than", "greater_than_or_equal", "less_than", "less_than_or_equal", "exists"]
  for (const [field, value, allowed] of cases) {
    for (const operator of operators) {
      const issue = routerConditionIssue({ field, operator, value: operator === "exists" ? null : value })
      assert.equal(issue?.code ?? null, allowed.includes(operator) ? null : "condition_operator_invalid", `${field}: ${operator}`)
    }
  }
  for (const value of ["vision", "", true, 1, null]) {
    assert.equal(routerConditionIssue({ field: "required_capability", operator: "equals", value })?.code, "condition_capability_invalid")
  }
  assert.equal(routerConditionIssue({ field: "required_capability", operator: "equals", value: "tools" }), null)
  assert.equal(routerConditionIssue({ field: "request_parameter", operator: "matches_any", value: " , ; | \n" })?.code, "condition_keywords_empty")
})

test("field and operator changes clear incompatible values without restoring hidden data", () => {
  const keyword = { field: "request_parameter", operator: "contains", value: "debug" }
  assert.deepEqual(changeRouterConditionField(keyword, "prompt_length"), { field: "prompt_length", operator: "equals", value: null })
  assert.deepEqual(changeRouterConditionField(keyword, "required_capability"), { field: "required_capability", operator: "equals", value: null })
  assert.deepEqual(changeRouterConditionField({ ...keyword, value: "tools" }, "required_capability"), { field: "required_capability", operator: "equals", value: "tools" })
  assert.equal(changeRouterConditionField({ field: "prompt_length", operator: "equals", value: 0 }, "prompt_length").value, 0)
  assert.equal(changeRouterConditionField({ field: "prompt_length", operator: "equals", value: 0 }, "task_type").value, null)
  const exists = changeRouterConditionOperator(keyword, "exists")
  assert.deepEqual(exists, { ...keyword, operator: "exists", value: null })
  assert.equal(changeRouterConditionOperator(exists, "equals").value, null)
  assert.equal(changeRouterConditionOperator({ ...exists, value: "hidden" }, "equals").value, null)
  assert.equal(routerConditionIssue({ ...exists, value: "hidden" })?.code, "condition_exists_value")
})

test("draft reload preserves typed custom fields, invalid legacy values and unrelated graph data", () => {
  for (const condition of [
    { field: "prompt_length", operator: "equals", value: 0 },
    { field: "prompt_length", operator: "equals", value: "100" },
    { field: "custom_score", operator: "greater_than", value: 0.5 },
    { field: "custom_flag", operator: "equals", value: false },
    { field: "custom_label", operator: "contains", value: "debug" },
  ]) {
    const definition = singleBranchCondition("Match")
    definition.nodes[1].condition = condition
    const before = structuredClone(definition)
    const reloaded = normalizeRouterDefinition(JSON.parse(JSON.stringify(definition)))
    assert.deepEqual(reloaded.nodes[1].condition, condition)
    assert.deepEqual(reloaded.edges, before.edges)
    assert.deepEqual(reloaded.nodes.map(({ id, position, label }) => ({ id, position, label })), before.nodes.map(({ id, position, label }) => ({ id, position, label })))
    assert.deepEqual(definition, before)
    const issues = validateRouterConditions(reloaded)
    assert.equal(issues.length, typeof condition.value === "string" && condition.field === "prompt_length" ? 1 : 0)
  }
})

test("invalid condition validation stops before draft persistence or API validation", async () => {
  const source = readFileSync("frontend/src/pages/model-router-page.tsx", "utf8")
  const start = source.indexOf("  const runValidation = ")
  const end = source.indexOf("\n  const runPublish = ", start)
  assert.ok(start >= 0 && end > start)
  for (const value of ["", "100", 0.5, -1, 100, 0]) {
    const definition = singleBranchCondition("Match")
    definition.nodes[1].condition = { field: "prompt_length", operator: "equals", value }
    const calls = []
    let displayed
    const run = runInNewContext(`${source.slice(start, end)}\nrunValidation`, {
      draft: { definition }, validateRouterConditions,
      setValidation: (value) => { displayed = value },
      persistDraft: async () => { calls.push("save"); return { id: "router" } },
      validate: { mutateAsync: async (id) => { calls.push(`validate:${id}`); return { valid: true, issues: [] } } },
    })
    const result = await run()
    if (typeof value === "number" && Number.isInteger(value) && value >= 0) {
      assert.equal(result.valid, true)
      assert.deepEqual(calls, ["save", "validate:router"])
    } else {
      assert.equal(result.valid, false)
      assert.equal(displayed, result)
      assert.equal(result.issues[0].node_id, definition.nodes[1].id)
      assert.deepEqual(calls, [])
    }
  }
})

test("shared condition labels, help and validation errors translate in every phrase catalog", async () => {
  const frontendRequire = createRequire(resolve("frontend/package.json"))
  const { rolldown } = await import(frontendRequire.resolve("rolldown"))
  const errors = [
    null,
    { field: "prompt_length", operator: "equals", value: "100" },
    { field: "prompt_length", operator: "equals", value: null },
    { field: "prompt_length", operator: "contains", value: "1" },
    { field: "required_capability", operator: "equals", value: "vision" },
    { field: "task_type", operator: "equals", value: "" },
    { field: "task_type", operator: "exists", value: "hidden" },
    { field: "request_parameter", operator: "matches_any", value: ", ; |" },
  ].map((condition) => routerConditionIssue(condition).message)
  const phrases = [
    ...ROUTER_CONDITION_FIELDS.flatMap((field) => [field.label, field.help].filter(Boolean)),
    ...errors, "比较值（字符）", "字段已更改，不兼容的比较值已清除。",
    "自定义上下文字段保留原定义，内置字段规则不适用。",
  ]
  for (const [locale, functionName] of [
    ["en", "translateToEnglish"], ["ko", "translateToKorean"], ["ja", "translateToJapanese"],
  ]) {
    const bundle = await rolldown({ input: resolve(`frontend/src/locales/${locale}.ts`), logLevel: "silent" })
    let code
    try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
    finally { await bundle.close() }
    const exports = {}
    runInNewContext(code, { exports })
    for (const phrase of phrases) {
      const translated = exports[functionName](phrase)
      assert.notEqual(translated, phrase, `${locale}: ${phrase}`)
      if (locale !== "ja") assert.doesNotMatch(translated, /[\u4e00-\u9fff]/, `${locale}: ${translated}`)
    }
  }
})

test("the shared component produces identical typed edits for both layout callbacks", async () => {
  const frontendRequire = createRequire(resolve("frontend/package.json"))
  const { rolldown } = await import(frontendRequire.resolve("rolldown"))
  const entry = resolve("frontend/src/components/model-router/router-condition-editor.tsx")
  const bundle = await rolldown({
    input: entry, logLevel: "silent",
    external: (name) => name === "react" || name.startsWith("react/") || name.includes("../ui/"),
    transform: { jsx: { runtime: "automatic" } },
  })
  let code
  try { code = (await bundle.generate({ format: "cjs" })).output[0].code }
  finally { await bundle.close() }
  const primitive = () => null
  const Select = () => null
  const SelectValue = () => null
  const Input = () => null
  let states = []
  let cursor = 0
  let rerender = false
  const imports = {
    react: {
      useId: () => "condition-test",
      useState(initial) {
        const index = cursor++
        if (!(index in states)) states[index] = initial
        return [states[index], (value) => { states[index] = value; rerender = true }]
      },
    },
    "react/jsx-runtime": frontendRequire("react/jsx-runtime"),
    "../ui/input": { Input },
    "../ui/select": { Select, SelectContent: primitive, SelectItem: primitive, SelectTrigger: primitive, SelectValue },
  }
  const exports = {}
  runInNewContext(code, { exports, require: (name) => {
    assert.ok(imports[name], name)
    return imports[name]
  } })
  const elements = (element) => {
    if (!element || typeof element !== "object") return []
    if (Array.isArray(element)) return element.flatMap(elements)
    return [element, ...elements(element.props?.children)]
  }
  const original = singleBranchCondition("Match")
  original.nodes[1].condition = { field: "request_parameter", operator: "contains", value: "debug" }
  const results = []
  for (const surface of ["form", "canvas"]) {
    states = []
    let definition = structuredClone(original)
    const render = () => {
      for (let attempt = 0; attempt < 5; attempt += 1) {
        cursor = 0
        rerender = false
        const element = exports.RouterConditionEditor({
          node: definition.nodes[1],
          onChange: (node) => {
            const next = { ...definition, nodes: definition.nodes.map((item) => item.id === node.id ? node : item) }
            if (surface === "canvas" && JSON.stringify(next) === JSON.stringify(definition)) return
            definition = next
          },
        })
        if (!rerender) return elements(element)
      }
      assert.fail("condition editor did not settle after a changed condition")
    }
    const select = (value) => render().find((element) => element.type === Select && element.props.value === value)
    const labels = () => render().filter((element) => element.type === SelectValue).map((element) => element.props.children)
    assert.deepEqual(labels().slice(0, 2), ["用户问题文本", "包含"])
    select("request_parameter").props.onValueChange("prompt_length")
    assert.deepEqual(labels().slice(0, 2), ["问题长度", "等于"])
    assert.equal(definition.nodes[1].condition.value, null, surface)
    assert.ok(render().some((element) => element.props?.role === "status"))
    const input = () => render().find((element) => element.type === Input)
    assert.equal(input().props.type, "number")
    input().props.onChange({ target: { value: "100" } })
    assert.equal(definition.nodes[1].condition.value, 100)
    for (const [sequence, expected] of [
      [["0", "00", "001"], 1],
      [["1", "10", "10.0", "10.05"], "10.05"],
      [["1", "", "1e0", "1e00", "1e001"], 10],
      [["0", "-0", "-00"], 0],
    ]) {
      input().props.onChange({ target: { value: "" } })
      const localKey = input().key
      for (const raw of sequence) {
        input().props.onChange({ target: { value: raw } })
        assert.equal(input().props.value, raw, `${surface}: no-op numeric spelling ${raw}`)
        assert.equal(input().key, localKey, `${surface}: same-number edits keep the native input`)
      }
      assert.ok(definition.nodes[1].condition.value === expected)
    }
    const editingKey = input().key
    for (const raw of ["", "1", "", "1e1", "1e10"]) {
      input().props.onChange({ target: { value: raw } })
      assert.equal(input().props.value, raw, `${surface}: numeric spelling ${raw}`)
      assert.equal(input().key, editingKey, "local keystrokes keep the native input")
    }
    assert.equal(definition.nodes[1].condition.value, 10000000000)
    assert.equal(routerConditionIssue(definition.nodes[1].condition), null)
    definition.nodes[1].condition = structuredClone(definition.nodes[1].condition)
    assert.equal(input().props.value, "10000000000", "external reload resets the local spelling")
    assert.notEqual(input().key, editingKey, "external reload resets native editing")
    for (const raw of ["", "1", "", "1e3", "1e30", "1e309"]) {
      input().props.onChange({ target: { value: raw } })
      assert.equal(input().props.value, raw, `${surface}: overflow spelling ${raw}`)
    }
    assert.equal(routerConditionIssue(definition.nodes[1].condition)?.code, "condition_number_invalid")
    input().props.onChange({ target: { value: "" } })
    assert.equal(definition.nodes[1].condition.value, null)
    assert.equal(input().props.value, "")
    for (const transition of ["reload", "operator"]) {
      input().props.onChange({ target: { value: "1" } })
      input().props.onChange({ target: { value: "" } })
      const incompleteKey = input().key
      assert.equal(definition.nodes[1].condition.value, null)
      if (transition === "reload") {
        definition = normalizeRouterDefinition(JSON.parse(JSON.stringify(definition)))
      } else {
        select("equals").props.onValueChange("greater_than")
      }
      assert.equal(input().props.value, "")
      assert.notEqual(input().key, incompleteKey, `${transition}: discard the native incomplete exponent`)
      input().props.onChange({ target: { value: "2" } })
      assert.equal(definition.nodes[1].condition.value, 2)
    }
    select("greater_than").props.onValueChange("equals")
    select("equals").props.onValueChange("exists")
    assert.equal(input(), undefined)
    assert.equal(definition.nodes[1].condition.value, null)
    select("exists").props.onValueChange("equals")
    assert.equal(definition.nodes[1].condition.value, null)
    input().props.onChange({ target: { value: "0" } })
    const reloaded = normalizeRouterDefinition(JSON.parse(JSON.stringify(definition)))
    assert.equal(reloaded.nodes[1].condition.value, 0)
    assert.deepEqual(reloaded.edges, original.edges)
    assert.deepEqual(reloaded.nodes.filter((node) => node.type !== "condition"), original.nodes.filter((node) => node.type !== "condition"))
    results.push(reloaded)
    definition.nodes[1].condition = { field: "required_capability", operator: "equals", value: "旧能力" }
    const capability = labels()[2]
    assert.equal(capability.props["data-no-localize"], true)
    assert.equal(capability.props.children, "旧能力")
    assert.equal(definition.nodes[1].condition.value, "旧能力")
  }
  assert.deepEqual(results[0], results[1])
})
