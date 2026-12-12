import { useId, useState } from "react"

import type { ModelRouterNode } from "../../data-sources/apim/types"
import { Input } from "../ui/input"
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from "../ui/select"
import {
  ROUTER_CAPABILITY_VALUES,
  ROUTER_CONDITION_FIELDS,
  ROUTER_CONDITION_OPERATOR_LABELS,
  changeRouterConditionField,
  changeRouterConditionOperator,
  changeRouterConditionValue,
  routerConditionField,
  routerConditionIssue,
  type RouterCondition,
} from "./router-condition"

export function RouterConditionEditor({
  node,
  onChange,
}: {
  node: ModelRouterNode
  onChange: (node: ModelRouterNode) => void
}) {
  const id = useId()
  const [notice, setNotice] = useState<string | null>(null)
  const [numberInput, setNumberInput] = useState<{
    condition: ModelRouterNode["condition"]
    text: string
    revision: number
  }>({ condition: node.condition, text: String(node.condition?.value ?? ""), revision: 0 })
  const condition: RouterCondition = node.condition ?? { field: "task_type", operator: "equals", value: null }
  const spec = routerConditionField(condition.field)
  const issue = routerConditionIssue(node.condition)
  const operators = spec?.operators ?? [condition.operator]
  const unsupportedOperator = !operators.includes(condition.operator)
  const errorId = `${id}-error`
  const helpId = `${id}-help`
  const keywordsId = `${id}-keywords`
  const describedBy = [
    spec?.help ? helpId : null, issue ? errorId : null,
    condition.operator === "matches_any" ? keywordsId : null,
  ].filter(Boolean).join(" ") || undefined
  const update = (next: RouterCondition) => onChange({ ...node, condition: next })

  // Replacing an empty numeric input must also discard its native badInput buffer.
  if (numberInput.condition !== node.condition) {
    setNumberInput({
      condition: node.condition,
      text: String(condition.value ?? ""),
      revision: numberInput.revision + 1,
    })
  }

  return <>
    <label className="router-field" htmlFor={`${id}-field`}><span>判断字段</span>
      <Select value={condition.field} onValueChange={(field) => {
        if (!field) return
        const next = changeRouterConditionField(condition, field)
        setNotice(condition.value !== null && next.value === null && condition.field !== field
          ? "字段已更改，不兼容的比较值已清除。" : null)
        update(next)
      }}>
        <SelectTrigger id={`${id}-field`} aria-label="判断字段">
          <SelectValue>{spec ? spec.label : <span data-no-localize>{condition.field}</span>}</SelectValue>
        </SelectTrigger>
        <SelectContent>
          {ROUTER_CONDITION_FIELDS.map((field) => <SelectItem key={field.field} value={field.field}>{field.label}</SelectItem>)}
          {!spec && <SelectItem value={condition.field}><span data-no-localize>{condition.field}</span></SelectItem>}
        </SelectContent>
      </Select>
    </label>
    <label className="router-field" htmlFor={`${id}-operator`}><span>操作符</span>
      <Select value={condition.operator} disabled={!spec} onValueChange={(value) => {
        const operator = operators.find((item) => item === value)
        if (!operator) return
        setNotice(null)
        update(changeRouterConditionOperator(condition, operator))
      }}>
        <SelectTrigger id={`${id}-operator`} aria-label="操作符"
          aria-invalid={issue?.code === "condition_operator_invalid"} aria-describedby={issue ? errorId : undefined}>
          <SelectValue>{ROUTER_CONDITION_OPERATOR_LABELS[condition.operator]}</SelectValue>
        </SelectTrigger>
        <SelectContent>
          {operators.map((operator) => <SelectItem key={operator} value={operator}>{ROUTER_CONDITION_OPERATOR_LABELS[operator]}</SelectItem>)}
          {unsupportedOperator && <SelectItem value={condition.operator} disabled>{ROUTER_CONDITION_OPERATOR_LABELS[condition.operator]}</SelectItem>}
        </SelectContent>
      </Select>
    </label>
    {condition.operator !== "exists" && <label className="router-field" htmlFor={`${id}-value`}>
      <span>{spec?.valueType === "number" ? "比较值（字符）" : "比较值"}</span>
      {spec?.valueType === "capability" ? <Select
        value={typeof condition.value === "string" ? condition.value : ""}
        onValueChange={(value) => {
          if (!ROUTER_CAPABILITY_VALUES.some((item) => item === value) || !value) return
          setNotice(null)
          update(changeRouterConditionValue(condition, value))
        }}>
        <SelectTrigger id={`${id}-value`} aria-label="比较值" aria-invalid={Boolean(issue)} aria-describedby={describedBy}>
          <SelectValue placeholder="请选择 chat 或 tools。">
            {typeof condition.value === "string" && condition.value
              ? <span data-no-localize>{condition.value}</span> : undefined}
          </SelectValue>
        </SelectTrigger>
        <SelectContent>
          {ROUTER_CAPABILITY_VALUES.map((value) => <SelectItem key={value} value={value}>{value}</SelectItem>)}
          {typeof condition.value === "string" && condition.value
            && !ROUTER_CAPABILITY_VALUES.some((value) => value === condition.value)
            && <SelectItem value={condition.value} disabled><span data-no-localize>{condition.value}</span></SelectItem>}
        </SelectContent>
      </Select> : <Input
        key={numberInput.revision}
        id={`${id}-value`}
        aria-invalid={Boolean(issue)}
        aria-describedby={describedBy}
        type={spec?.valueType === "number" ? "number" : "text"}
        min={spec?.valueType === "number" ? 0 : undefined}
        step={spec?.valueType === "number" ? 1 : undefined}
        readOnly={!spec}
        data-no-localize
        value={spec?.valueType === "number" ? numberInput.text : String(condition.value ?? "")}
        onChange={(event) => {
          const next = changeRouterConditionValue(condition, event.target.value)
          // Keep exponent prefixes intact while storing the typed JSON number.
          setNumberInput({
            condition: next, text: event.target.value, revision: numberInput.revision,
          })
          setNotice(null)
          update(next)
        }}
      />}
    </label>}
    {condition.operator === "matches_any" && <small id={keywordsId} className="router-field-help">多个关键词用逗号分隔，如：证明, 算法, theorem</small>}
    {spec?.help && <small id={helpId} className="router-field-help">{spec.help}</small>}
    {!spec && <small className="router-field-help">自定义上下文字段保留原定义，内置字段规则不适用。</small>}
    {issue && <div id={errorId} role="alert" aria-labelledby={`${id}-error-message`} className="router-condition-error">
      <span id={`${id}-error-message`}>{issue.message}</span>
      {condition.value !== null && <code>{JSON.stringify(condition.value)}</code>}
    </div>}
    {notice && <small role="status" className="router-field-help">{notice}</small>}
  </>
}
