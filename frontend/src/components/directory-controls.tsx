import { useEffect, useState, type ReactNode } from "react"
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "./ui/alert-dialog"
import {
  Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue,
} from "./ui/select"
import { DIRECTORY_BEFORE_LEAVE_EVENT, type DirectoryLeaveRequest } from "../lib/navigation"

export { confirmDirectoryLeave } from "../lib/navigation"

export function useDirectoryLeaveGuard(dirty: boolean) {
  const [pending, setPending] = useState<{
    onConfirm: () => void; message: string
  } | null>(null)
  const confirmLeave = (onConfirm: () => void,
    message = "当前更改尚未保存。离开后将丢失这些更改。") => {
    if (dirty) setPending({ onConfirm, message })
    else onConfirm()
  }
  useEffect(() => {
    if (!dirty) return
    const guard = (event: Event) => {
      if (event.defaultPrevented) return
      event.preventDefault()
      setPending({
        onConfirm: (event as CustomEvent<DirectoryLeaveRequest>).detail.onConfirm,
        message: "当前更改尚未保存。离开后将丢失这些更改。",
      })
    }
    const unload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = "" }
    window.addEventListener(DIRECTORY_BEFORE_LEAVE_EVENT, guard)
    window.addEventListener("beforeunload", unload)
    return () => {
      window.removeEventListener(DIRECTORY_BEFORE_LEAVE_EVENT, guard)
      window.removeEventListener("beforeunload", unload)
    }
  }, [dirty])
  return {
    confirmLeave,
    leaveDialog: <AlertDialog open={pending !== null} onOpenChange={(open) => { if (!open) setPending(null) }}>
      <AlertDialogContent className="model-delete-dialog directory-leave-dialog" forceRenderBackdrop>
        <div className="model-delete-body"><AlertDialogHeader>
          <AlertDialogTitle>放弃未保存的更改？</AlertDialogTitle>
          <AlertDialogDescription>{pending?.message}</AlertDialogDescription>
        </AlertDialogHeader></div>
        <AlertDialogFooter className="model-delete-footer">
          <AlertDialogCancel>继续编辑</AlertDialogCancel>
          <AlertDialogAction variant="destructive" onClick={() => {
            const action = pending?.onConfirm
            setPending(null)
            action?.()
          }}>放弃更改</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>,
  }
}

export function DirectorySelect({ label, value, items, onChange, disabled = false, required = false }: {
  label: string; value: string; items: Array<{ value: string; label: string; display?: ReactNode }>
  onChange: (value: string) => void; disabled?: boolean; required?: boolean
}) {
  const selected = items.find((item) => item.value === value)
  const selectedLabel = selected?.label ?? label
  return <Select items={items} value={value} onValueChange={(next) => next && onChange(next)} disabled={disabled} required={required}>
    <SelectTrigger aria-label={label} aria-required={required || undefined} title={selected?.display ? undefined : selectedLabel}>
      <SelectValue>{selected?.display ?? selectedLabel}</SelectValue>
    </SelectTrigger>
    <SelectContent className="directory-select-content" alignItemWithTrigger={false}><SelectGroup>
      {items.map((item) => <SelectItem key={item.value} value={item.value} title={item.display ? undefined : item.label}>{item.display ?? item.label}</SelectItem>)}
    </SelectGroup></SelectContent>
  </Select>
}

export function DirectorySkeletonRows({ columns }: { columns: number }) {
  return Array.from({ length: 6 }, (_, row) => <tr key={row} className="directory-skeleton-row" aria-hidden="true">
    {Array.from({ length: columns }, (_, column) => <td key={column}><span className="directory-skeleton-cell">
      <i className="infrastructure-skeleton-line directory-skeleton" />
      {(column === 0 || column === 1 || column === 3) && <i className="infrastructure-skeleton-line directory-skeleton short" />}
    </span></td>)}
  </tr>)
}

export function DirectoryListSkeleton() {
  return <div className="directory-list-skeleton" role="status" aria-label="正在加载" aria-busy="true">
    {Array.from({ length: 6 }, (_, row) => <div key={row} className="directory-skeleton-list-row" aria-hidden="true">
      <i className="infrastructure-skeleton-line directory-skeleton directory-skeleton-icon" />
      <span className="directory-skeleton-cell"><i className="infrastructure-skeleton-line directory-skeleton" />
        <i className="infrastructure-skeleton-line directory-skeleton short" /></span>
    </div>)}
  </div>
}
