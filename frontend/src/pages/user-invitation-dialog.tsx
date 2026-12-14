import { useId, useState, type FormEvent } from "react"
import { useMutation } from "@tanstack/react-query"
import { Mail, RefreshCw } from "lucide-react"

import {
  directoryApi, type DirectoryInvitationResult, type DirectoryPerson,
} from "../data-sources/apim/api/organization-management"
import { Alert, AlertDescription } from "../components/ui/alert"
import { Badge } from "../components/ui/badge"
import { Button } from "../components/ui/button"
import { Checkbox } from "../components/ui/checkbox"
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "../components/ui/dialog"
import { useLocale } from "../locales/index"

export function canInvitePerson(person: DirectoryPerson) {
  return person.app_user_id === null && person.status === "active"
    && !person.manual_disabled && !person.source_disabled && !person.externally_managed
    && Boolean(person.department_id)
}

export function UserInvitationDialog({ people, onClose, onSent }: {
  people: DirectoryPerson[]; onClose: () => void; onSent: () => void
}) {
  const labelId = useId()
  const { locale } = useLocale()
  const candidates = people.filter(canInvitePerson)
  const [selected, setSelected] = useState(() => new Set(candidates.map((person) => person.id)))
  const mutation = useMutation({
    mutationFn: () => directoryApi.invitePeople([...selected], locale),
    onSuccess: (results) => {
      setSelected(new Set(results.filter((result) => result.status === "failed")
        .map((result) => result.person_id)))
      onSent()
    },
  })
  const results = new Map<string, DirectoryInvitationResult>(
    mutation.data?.map((result) => [result.person_id, result]),
  )
  const close = () => { if (!mutation.isPending) onClose() }
  const submit = (event: FormEvent) => {
    event.preventDefault()
    mutation.mutate()
  }
  return <Dialog open onOpenChange={(open) => { if (!open) close() }}>
    <DialogContent className="directory-dialog invitation-dialog">
      <DialogHeader>
        <DialogTitle>发送注册邀请</DialogTitle>
        <DialogDescription>
          向所选人员发送注册链接，由员工验证邮箱并设置密码。部门、权限和预算保持不变。
        </DialogDescription>
      </DialogHeader>
      <form onSubmit={submit}>
        {candidates.length > 1 && <label className="invitation-select-all">
          <Checkbox checked={selected.size === candidates.length}
            disabled={mutation.isPending}
            onCheckedChange={(checked) => setSelected(checked
              ? new Set(candidates.map((person) => person.id)) : new Set())} />
          <span>选择当前页人员</span>
        </label>}
        <div className="invitation-person-list">
          {candidates.map((person) => {
            const result = results.get(person.id)
            return <div className="invitation-person" key={person.id}>
              <label>
                <Checkbox aria-labelledby={`${labelId}-name-${person.id}`} checked={selected.has(person.id)}
                  disabled={mutation.isPending} onCheckedChange={(checked) => setSelected((current) => {
                    const next = new Set(current)
                    if (checked) next.add(person.id); else next.delete(person.id)
                    return next
                  })} />
                <span data-no-localize>
                  <strong id={`${labelId}-name-${person.id}`}>{person.display_name}</strong>
                  <small>{person.contact_email || person.governance_user_id}</small>
                </span>
              </label>
              {result && <Badge variant="outline">
                {result.status === "sent" ? "邀请已发送" : "邀请未完成"}
              </Badge>}
              {result?.detail && <p className="login-error" role="alert">{result.detail}</p>}
            </div>
          })}
          {candidates.length === 0 && <p>当前页没有可邀请的人员。</p>}
        </div>
        {mutation.error && <Alert><AlertDescription>{mutation.error.message}</AlertDescription></Alert>}
        <DialogFooter>
          <Button type="button" variant="outline" onClick={close} disabled={mutation.isPending}>关闭</Button>
          <Button type="submit" disabled={mutation.isPending || selected.size === 0}>
            {mutation.isPending ? <RefreshCw className="spin" /> : <Mail />}
            <span>{mutation.isPending ? "正在发送…" : "发送注册邀请"}</span>
            <span data-no-localize>{selected.size}</span>
          </Button>
        </DialogFooter>
      </form>
    </DialogContent>
  </Dialog>
}
