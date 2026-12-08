import type {
  ModelRouterConditionOperator,
  ModelRouterDefinition,
  ModelRouterNode,
  ModelRouterValidationIssue,
} from "../../data-sources/apim/types"

export type RouterCondition = NonNullable<ModelRouterNode["condition"]>

export const ROUTER_CONDITION_OPERATOR_LABELS: Record<ModelRouterConditionOperator, string> = {
  equals: "等于",
  not_equals: "不等于",
  contains: "包含",
  matches_any: "包含任一关键词",
  greater_than: "大于",
  greater_than_or_equal: "大于或等于",
  less_than: "小于",
  less_than_or_equal: "小于或等于",
  exists: "存在",
}

const EQUALITY_OPERATORS: readonly ModelRouterConditionOperator[] = [
  "equals", "not_equals", "exists",
]
const TEXT_OPERATORS: readonly ModelRouterConditionOperator[] = [
  "equals", "not_equals", "contains", "matches_any", "exists",
]

type ConditionField = {
  field: string
  label: string
  valueType: "text" | "number" | "capability"
  operators: readonly ModelRouterConditionOperator[]
  help?: string
}

export const ROUTER_CONDITION_FIELDS: readonly ConditionField[] = [
  {
    field: "task_type", label: "任务类型", valueType: "text", operators: TEXT_OPERATORS,
    help: "任务标签由客户端提供。",
  },
  {
    field: "request_parameter", label: "用户问题文本", valueType: "text", operators: TEXT_OPERATORS,
    help: "此字段是提取后的用户问题文本，不是任意 JSON 参数。",
  },
  {
    field: "prompt_length", label: "问题长度", valueType: "number",
    operators: [
      "equals", "not_equals", "greater_than", "greater_than_or_equal",
      "less_than", "less_than_or_equal", "exists",
    ],
    help: "长度单位为字符，仅接受有限的非负整数。",
  },
  { field: "user_id", label: "用户标识", valueType: "text", operators: EQUALITY_OPERATORS },
  {
    field: "required_capability", label: "所需能力",
    valueType: "capability", operators: EQUALITY_OPERATORS,
  },
]

export const ROUTER_CAPABILITY_VALUES = ["chat", "tools"] as const

export function routerConditionField(field: string) {
  return ROUTER_CONDITION_FIELDS.find((item) => item.field === field)
}

function conditionValueIssue(condition: RouterCondition) {
  const spec = routerConditionField(condition.field)
  if (!spec) return null
  if (condition.operator === "exists") {
    return condition.value === null ? null : {
      code: "condition_exists_value",
      message: "存在判断的比较值必须为 null，请重新选择存在操作符。",
    }
  }
  if (spec.valueType === "number") {
    if (typeof condition.value === "string" && condition.value.trim()
      && Number.isFinite(Number(condition.value))
      && Number.isInteger(Number(condition.value)) && Number(condition.value) >= 0) {
      return {
        code: "condition_number_legacy",
        message: "问题长度仍为数字字符串，请重新输入数字后再发布。",
      }
    }
    return typeof condition.value === "number" && Number.isFinite(condition.value)
      && Number.isInteger(condition.value) && condition.value >= 0 ? null : {
        code: "condition_number_invalid",
        message: "问题长度必须为有限的非负整数。",
      }
  }
  if (spec.valueType === "capability") {
    return ROUTER_CAPABILITY_VALUES.some((value) => value === condition.value) ? null : {
      code: "condition_capability_invalid",
      message: "请选择 chat 或 tools。",
    }
  }
  if (typeof condition.value !== "string" || !condition.value.trim()) {
    return { code: "condition_text_invalid", message: "请输入非空文本比较值。" }
  }
  if (condition.operator === "matches_any"
    && !condition.value.split(/[,;\n|，；]+/).some((value) => value.trim())) {
    return { code: "condition_keywords_empty", message: "请输入至少一个关键词。" }
  }
  return null
}

export function routerConditionIssue(condition: RouterCondition | null) {
  if (!condition) return { code: "condition_missing", message: "请配置判断条件。" }
  const spec = routerConditionField(condition.field)
  if (spec && !spec.operators.includes(condition.operator)) {
    return { code: "condition_operator_invalid", message: "当前字段不支持此操作符。" }
  }
  return conditionValueIssue(condition)
}

export function validateRouterConditions(definition: ModelRouterDefinition): ModelRouterValidationIssue[] {
  return definition.nodes.flatMap((node) => {
    if (node.type !== "condition") return []
    const issue = routerConditionIssue(node.condition)
    return issue ? [{ ...issue, node_id: node.id }] : []
  })
}

export function changeRouterConditionField(condition: RouterCondition, field: string): RouterCondition {
  if (field === condition.field) return condition
  const spec = routerConditionField(field)
  const operator = !spec || spec.operators.includes(condition.operator)
    ? condition.operator : "equals"
  const next = { field, operator, value: operator === "exists" ? null : condition.value }
  return conditionValueIssue(next) ? { ...next, value: null } : next
}

export function changeRouterConditionOperator(
  condition: RouterCondition, operator: ModelRouterConditionOperator,
): RouterCondition {
  return {
    ...condition,
    operator,
    value: operator === "exists" || condition.operator === "exists" ? null : condition.value,
  }
}

export function changeRouterConditionValue(condition: RouterCondition, value: string): RouterCondition {
  let nextValue: RouterCondition["value"] = value
  if (routerConditionField(condition.field)?.valueType === "number") {
    if (!value.trim()) {
      nextValue = null
    } else {
      const number = Number(value)
      nextValue = Number.isFinite(number) && Number.isInteger(number) && number >= 0 ? number : value
    }
  }
  // Canvas skips unchanged JSON, so local spelling-only edits must retain this identity.
  return condition.value === nextValue ? condition : { ...condition, value: nextValue }
}
