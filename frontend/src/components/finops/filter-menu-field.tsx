import { ChevronDown, type LucideIcon } from "lucide-react"

import { Button } from "../ui/button"
import {
  DropdownMenu, DropdownMenuCheckboxItem, DropdownMenuContent, DropdownMenuGroup,
  DropdownMenuLabel, DropdownMenuTrigger,
} from "../ui/dropdown-menu"
import {
  Select, SelectContent, SelectGroup, SelectItem, SelectLabel, SelectTrigger, SelectValue,
} from "../ui/select"
import { usageSelection } from "../../lib/usage-filter-scope"

const ALL_OPTION = "__all__"

export function FilterMenuField({
  label,
  icon: Icon,
  value,
  options,
  onChange,
  allowAll = true,
  active,
  showLabel = false,
  showChevron = false,
}: {
  label: string
  icon: LucideIcon
  value?: string
  options: Array<{ value: string; label: string }>
  onChange: (value: string | undefined) => void
  allowAll?: boolean
  active?: boolean
  showLabel?: boolean
  showChevron?: boolean
}) {
  const items = allowAll ? [{ value: ALL_OPTION, label: "全部" }, ...options] : options
  return <Select items={items} value={value ?? ALL_OPTION}
    onValueChange={next => onChange(next === ALL_OPTION || next === null ? undefined : next)}>
    <SelectTrigger size="sm" aria-label={label}
      className={showChevron || showLabel ? "finops-filter-select finops-scope-filter-trigger" : "finops-filter-select"}
      data-active={(active ?? Boolean(value)) || undefined}>
      <Icon aria-hidden="true" />
      {showLabel && <span className="finops-filter-label">{label}</span>}
      <SelectValue data-no-localize={showLabel && Boolean(value) || undefined} />
    </SelectTrigger>
    <SelectContent align="start" alignItemWithTrigger={false} className="finops-filter-select-options">
      <SelectGroup><SelectLabel>{label}</SelectLabel>
        {items.map(option => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}
      </SelectGroup>
    </SelectContent>
  </Select>
}

export function MultiSelectFilterField({
  label, icon: Icon, value, options, onChange, active, translateValues = false,
}: {
  label: string
  icon: LucideIcon
  value: string[]
  options: Array<{ value: string; label: string }>
  onChange: (value: string[]) => void
  active?: boolean
  translateValues?: boolean
}) {
  const items = [{ value: ALL_OPTION, label: "全部" }, ...options]
  const selected = options.filter(row => value.includes(row.value))
  const text = selected.length ? selected.map(row => row.label).join(", ") : "全部"
  return <div className="finops-filter-setting">
    <DropdownMenu>
      <DropdownMenuTrigger render={<Button variant="outline" size="sm" aria-label={label} title={text}
        className="finops-filter-menu-trigger finops-scope-filter-trigger"
        data-active={(active ?? value.length > 0) || undefined}>
        <Icon size={14} aria-hidden="true" />
        <span className="finops-scope-filter-label">{label}</span>
        <span className="finops-scope-filter-value" data-no-localize={!translateValues && selected.length > 0 || undefined}>
          {selected.length > 1 ? `${selected[0].label} +${selected.length - 1}` : text}
        </span>
        <ChevronDown size={14} aria-hidden="true" />
      </Button>} />
      <DropdownMenuContent align="start" className="finops-filter-menu-options">
        <DropdownMenuGroup><DropdownMenuLabel>{label}</DropdownMenuLabel>
          {items.map(option => <DropdownMenuCheckboxItem key={option.value}
            checked={option.value === ALL_OPTION ? value.length === 0 : value.includes(option.value)}
            closeOnClick={false} title={option.label}
            data-no-localize={!translateValues && option.value !== ALL_OPTION || undefined}
            onCheckedChange={checked => onChange(option.value === ALL_OPTION ? []
              : usageSelection(checked ? [...value, option.value] : value.filter(item => item !== option.value)))}>
            <Icon size={16} aria-hidden="true" />{option.label}
          </DropdownMenuCheckboxItem>)}
        </DropdownMenuGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  </div>
}
