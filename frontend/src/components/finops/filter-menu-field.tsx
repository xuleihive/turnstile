import { ChevronDown, type LucideIcon } from "lucide-react"

import { Button } from "../ui/button"
import {
  DropdownMenu, DropdownMenuCheckboxItem, DropdownMenuContent, DropdownMenuGroup,
  DropdownMenuLabel, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger,
} from "../ui/dropdown-menu"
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
  localizeOptions = true,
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
  localizeOptions?: boolean
}) {
  const selected = options.find(option => option.value === value)
  const isActive = active ?? Boolean(value)
  return <div className="finops-filter-setting">
    <DropdownMenu>
      <DropdownMenuTrigger render={<Button variant="outline" size="sm" aria-label={label}
        className={showLabel || showChevron ? "finops-filter-menu-trigger finops-scope-filter-trigger" : "finops-filter-menu-trigger"}
        data-active={isActive || undefined}>
        <Icon size={14} aria-hidden="true" />
        {showLabel ? <>
          <span className="finops-scope-filter-label">{label}</span>
          {selected ? <span key="selected-value" className="finops-scope-filter-value" title={localizeOptions ? selected.label : undefined}>{localizeOptions
            ? selected.label
            : <span data-no-localize title={selected.label}>{selected.label}</span>}</span>
            : <span key="all-value" className="finops-scope-filter-value">全部</span>}
        </> : <span>{selected && !localizeOptions ? <span data-no-localize title={selected.label}>{selected.label}</span> : selected?.label ?? label}</span>}
        {(showLabel || showChevron) && <ChevronDown size={14} aria-hidden="true" />}
      </Button>} />
      <DropdownMenuContent align="start" className="finops-filter-menu-options">
        <DropdownMenuGroup><DropdownMenuLabel>{label}</DropdownMenuLabel></DropdownMenuGroup>
        <DropdownMenuRadioGroup value={value ?? ALL_OPTION}
          onValueChange={next => onChange(next === ALL_OPTION ? undefined : next)}>
          {allowAll && <DropdownMenuRadioItem value={ALL_OPTION}><Icon size={16} aria-hidden="true" />全部</DropdownMenuRadioItem>}
          {options.map(option => <DropdownMenuRadioItem key={option.value} value={option.value}>
            <Icon size={16} aria-hidden="true" /><span title={localizeOptions ? option.label : undefined}>{localizeOptions
              ? option.label : <span data-no-localize title={option.label}>{option.label}</span>}</span>
          </DropdownMenuRadioItem>)}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  </div>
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
      <DropdownMenuTrigger render={<Button variant="outline" size="sm" aria-label={label}
        className="finops-filter-menu-trigger finops-scope-filter-trigger"
        data-active={(active ?? value.length > 0) || undefined}>
        <Icon size={14} aria-hidden="true" />
        <span className="finops-scope-filter-label">{label}</span>
        <span className="finops-scope-filter-value" title={translateValues ? text : undefined}>
          {selected.length > 0 ? <>{translateValues ? selected[0].label
            : <span data-no-localize title={text}>{selected[0].label}</span>}
            {selected.length > 1 && ` +${selected.length - 1}`}</> : "全部"}
        </span>
        <ChevronDown size={14} aria-hidden="true" />
      </Button>} />
      <DropdownMenuContent align="start" className="finops-filter-menu-options">
        <DropdownMenuGroup><DropdownMenuLabel>{label}</DropdownMenuLabel>
          {items.map(option => <DropdownMenuCheckboxItem key={option.value}
            checked={option.value === ALL_OPTION ? value.length === 0 : value.includes(option.value)}
            closeOnClick={false}
            onCheckedChange={checked => onChange(option.value === ALL_OPTION ? []
              : usageSelection(checked ? [...value, option.value] : value.filter(item => item !== option.value)))}>
            <Icon size={16} aria-hidden="true" /><span title={translateValues || option.value === ALL_OPTION ? option.label : undefined}>
              {translateValues || option.value === ALL_OPTION ? option.label : <span data-no-localize title={option.label}>{option.label}</span>}
            </span>
          </DropdownMenuCheckboxItem>)}
        </DropdownMenuGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  </div>
}
