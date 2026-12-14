import { useEffect, useId, useMemo, useState, type FormEvent, type ReactNode } from "react"
import { Tabs as TabsPrimitive } from "@base-ui/react/tabs"
import { Tooltip } from "@base-ui/react/tooltip"
import { useMutation, useQueries, useQuery, useQueryClient } from "@tanstack/react-query"
import {
  Building2, ChevronLeft, ChevronRight, Ellipsis, FolderTree, Link2, Mail, PanelLeft,
  Pencil, Plus, RefreshCw, Save, Search, Shield, UserRound, Users, WalletCards,
} from "lucide-react"
import entraIdIcon from "../assets/providers/microsoft-entra-id.svg"
import {
  directoryApi, type DirectoryCapabilities, type DirectoryOrganization,
  type AdministratorScopeKind, type DirectoryPerson, type DirectoryUnit,
  createOrganizationWithConnection, directoryConnectionDraft,
} from "../data-sources/apim/api/organization-management"
import { Button } from "../components/ui/button"
import { ButtonGroup } from "../components/ui/button-group"
import { Input } from "../components/ui/input"
import { Textarea } from "../components/ui/textarea"
import { Checkbox } from "../components/ui/checkbox"
import { Switch } from "../components/ui/switch"
import { Alert, AlertDescription } from "../components/ui/alert"
import { Badge } from "../components/ui/badge"
import { Empty, EmptyContent, EmptyTitle } from "../components/ui/empty"
import { Field, FieldGroup, FieldLabel, FieldLegend, FieldSet } from "../components/ui/field"
import { Tabs, TabsContent } from "../components/ui/tabs"
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "../components/ui/dialog"
import {
  confirmDirectoryLeave, DirectoryListSkeleton, DirectorySelect as MenuSelect,
  DirectorySkeletonRows, useDirectoryLeaveGuard,
} from "../components/directory-controls"
import { DirectoryConnectionFields, DirectorySyncPanel } from "./directory-sync-panel"
import { canInvitePerson, UserInvitationDialog } from "./user-invitation-dialog"
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuGroup, DropdownMenuItem, DropdownMenuTrigger,
} from "../components/ui/dropdown-menu"
import { ResizableTable } from "../components/ui/resizable-table"
import { cn } from "../lib/utils"
import { useAuth } from "../providers/auth-provider"
import { useTimezone } from "../providers/timezone-provider"
import { getIntlLocale, useLocale } from "../locales/index"
import { FINOPS_NAVIGATE_EVENT, navigateOrganizationPage } from "../lib/navigation"
import { canAccessMenu } from "../lib/menu-access"
import { menuPermissionGroupNames, type MenuAdministratorScope, type MenuPermissionGroup } from "../api/auth"
import {
  directoryOrganizationSelection, directoryUnitSelection, managedDirectoryStatus,
  sortDirectoryNodes, visibleDirectoryOrganizations, visibleDirectoryUnits, type ManagedDirectoryStatus,
} from "../lib/directory-visibility"

const statusNames: Record<ManagedDirectoryStatus, string> = { active: "已启用", archived: "已归档" }
const peopleColumnMinWidths = [160, 160, 200, 160, 116, 100, 60] as const
const actionNames: Record<string, string> = {
  created: "新增", updated: "编辑", account_linked: "关联账号",
  account_auto_linked: "自动关联账号", status_changed: "状态变更",
  member_added: "添加成员",
  teams_updated: "团队成员变更", administrators_updated: "管理员变更", scheduled: "计划调岗",
  menu_administrators_updated: "菜单管理员变更",
  registration_invited: "发送注册邀请", account_registered: "账号注册",
}
type Editor = {
  kind: "organization" | "department" | "team" | "person"
  row?: DirectoryOrganization | DirectoryUnit | DirectoryPerson
}

function FormInput({ id, label, children }: { id: string; label: string; children: ReactNode }) {
  return <Field><FieldLabel htmlFor={id}>{label}</FieldLabel>{children}</Field>
}

function DirectoryTreeSkeleton({ childrenOnly = false }: { childrenOnly?: boolean }) {
  const levels = childrenOnly ? [1, 2, 2, 1, 2] : [0, 1, 2, 2, 1, 2, 0, 1, 2]
  return <div className="directory-tree-skeleton" role="status" aria-label="正在加载" aria-busy="true">
    {levels.map((level, index) => <div key={index} className="directory-skeleton-node" data-level={level} aria-hidden="true">
      <i className="infrastructure-skeleton-line directory-skeleton directory-skeleton-icon" />
      <i className="infrastructure-skeleton-line directory-skeleton directory-skeleton-label" />
    </div>)}
  </div>
}

function DirectoryContentSkeleton() {
  return <div className="directory-content-skeleton" role="status" aria-label="正在加载" aria-busy="true">
    <div className="directory-context-heading" aria-hidden="true"><div>
      <i className="infrastructure-skeleton-line directory-skeleton directory-skeleton-title" />
    </div></div>
    <div className="infrastructure-skeleton-line directory-skeleton directory-skeleton-tabs" aria-hidden="true" />
    <div className="directory-toolbar" aria-hidden="true">
      <i className="infrastructure-skeleton-line directory-skeleton directory-skeleton-search" />
      <i className="infrastructure-skeleton-line directory-skeleton directory-skeleton-select" />
    </div>
    <div className="directory-people-panel" aria-hidden="true">
      <div className="directory-table-scroll"><ResizableTable className="directory-table directory-people-table" resizable={false} minWidths={peopleColumnMinWidths}>
        <colgroup>{peopleColumnMinWidths.map((width, index) => <col key={index} style={{ width }} />)}</colgroup>
        <thead><tr>{peopleColumnMinWidths.map((_, index) => <th key={index}>
          <i className="infrastructure-skeleton-line directory-skeleton" />
        </th>)}</tr></thead>
        <tbody><DirectorySkeletonRows columns={peopleColumnMinWidths.length} /></tbody>
      </ResizableTable></div>
      <div className="directory-pagination"><i className="infrastructure-skeleton-line directory-skeleton directory-skeleton-summary" /></div>
    </div>
  </div>
}

function MenuGroupTags({ groups, scopes = [] }: {
  groups: MenuPermissionGroup[]; scopes?: MenuAdministratorScope[]
}) {
  const admins = groups.filter((group) => group !== "user")
  return <div className="directory-permission-tags">
    {(admins.length ? admins : ["user"] as MenuPermissionGroup[]).map((group) => {
      const scopeNames = scopes.filter((scope) => `${scope.scope_kind}_admin` === group)
        .map((scope) => scope.scope_name).join("、")
      return scopeNames ? <Tooltip.Provider key={group} delay={200} closeDelay={100}>
        <Tooltip.Root>
          <Tooltip.Trigger render={<Badge variant="outline" />}>{menuPermissionGroupNames[group]}</Tooltip.Trigger>
          <Tooltip.Portal><Tooltip.Positioner side="top" sideOffset={6} className="field-help-positioner">
            <Tooltip.Popup className="field-help-popup" data-no-localize title={scopeNames}>{scopeNames}</Tooltip.Popup>
          </Tooltip.Positioner></Tooltip.Portal>
        </Tooltip.Root>
      </Tooltip.Provider> : <Badge key={group} variant="outline">{menuPermissionGroupNames[group]}</Badge>
    })}
  </div>
}

function DirectoryEditor({ editor, organizationId, departmentId, units, capabilities, onClose, onSaved }: {
  editor: Editor; organizationId: string; departmentId: string; units: DirectoryUnit[]
  capabilities: DirectoryCapabilities | undefined
  onClose: () => void; onSaved: (id: string, openSources?: boolean) => void
}) {
  const row = editor.row
  const person = editor.kind === "person" ? row as DirectoryPerson | undefined : undefined
  const entity = editor.kind !== "person" ? row as DirectoryOrganization | DirectoryUnit | undefined : undefined
  const [name, setName] = useState(person?.display_name ?? entity?.name ?? "")
  const [code, setCode] = useState(entity?.code ?? "")
  const [email, setEmail] = useState(person?.contact_email ?? (
    entity && "contact_email" in entity ? entity.contact_email ?? "" : ""
  ))
  const [password, setPassword] = useState("")
  const [primaryDepartmentId, setPrimaryDepartmentId] = useState("")
  const [employee, setEmployee] = useState(person?.employee_number ?? "")
  const menuGroups = person?.scope_menu_permission_groups ?? ["user"]
  const [description, setDescription] = useState(entity?.description ?? "")
  const [status, setStatus] = useState<ManagedDirectoryStatus>(managedDirectoryStatus(entity?.status ?? "active"))
  const creatingOrganization = editor.kind === "organization" && !entity
  const [source, setSource] = useState("manual")
  const [connection, setConnection] = useState(() => directoryConnectionDraft(capabilities ?? {}))
  const [createdOrganization, setCreatedOrganization] = useState<DirectoryOrganization>()
  const [dirty, setDirty] = useState(false)
  const { confirmLeave, leaveDialog } = useDirectoryLeaveGuard(dirty)
  const key = useMemo(() => crypto.randomUUID(), [])
  const connectionKey = useMemo(() => crypto.randomUUID(), [])
  const label = { organization: "组织", department: "部门", team: "团队", person: "人员" }[editor.kind]
  const mutation = useMutation({
    mutationFn: async () => {
      if (editor.kind === "person") {
        if (person) return directoryApi.updatePerson(person.id, {
          display_name: name, contact_email: email || null, employee_number: employee || null,
          expected_revision: person.revision,
        })
        return directoryApi.createPerson({
          organization_id: organizationId, display_name: name, email, password,
          department_id: primaryDepartmentId,
          employee_number: employee || null,
        }, key)
      }
      const value = { code, name, description, status, expected_revision: entity?.revision }
      if (editor.kind === "organization") {
        return entity ? directoryApi.updateOrganization(entity.id, { ...value, contact_email: email || null })
          : createOrganizationWithConnection({
            value: { name, description, status, contact_email: email || null },
            organizationKey: key, connectionKey,
            connection: source === "entra" ? connection : null,
            createdOrganization, onCreated: setCreatedOrganization,
          })
      }
      const unitValue = {
        ...value, kind: editor.kind,
        parent_unit_id: editor.kind === "team"
          ? (entity as DirectoryUnit | undefined)?.parent_unit_id ?? departmentId : null,
      }
      return entity ? directoryApi.updateUnit(entity.id, unitValue)
        : directoryApi.createUnit(organizationId, unitValue, key)
    },
    onSuccess: (saved) => onSaved(saved.id, creatingOrganization && source === "entra"),
  })
  const change = (setter: (value: string) => void) => (value: string) => {
    setter(value); setDirty(true)
  }
  const changeSource = (value: string) => {
    if (value !== source) {
      setSource(value); setDirty(true)
    }
  }
  const close = () => {
    if (mutation.isPending) return
    const message = createdOrganization
      ? "组织已创建。退出不会删除组织，未完成的连接可稍后配置。"
      : "当前更改尚未保存。离开后将丢失这些更改。"
    confirmLeave(() => {
      if (createdOrganization) onSaved(createdOrganization.id, true)
      else onClose()
    }, message)
  }
  const submit = (event: FormEvent) => { event.preventDefault(); mutation.mutate() }
  const contactEmailField = <FormInput id="directory-email" label={editor.kind === "person" && !person ? "邮箱" : "联系邮箱"}>
    <Input id="directory-email" type="email" value={email} required={editor.kind === "person" && !person} maxLength={255}
      disabled={person?.externally_managed || Boolean(createdOrganization)} onChange={(event) => change(setEmail)(event.target.value)} />
  </FormInput>
  const descriptionField = <FormInput id="directory-description" label="描述"><Textarea id="directory-description"
    value={description} maxLength={2000} disabled={Boolean(createdOrganization)}
    onChange={(event) => change(setDescription)(event.target.value)} /></FormInput>
  return <Dialog open onOpenChange={(open) => { if (!open) close() }}>
    <DialogContent className={cn("directory-dialog", creatingOrganization && "directory-organization-dialog")}>
      <DialogHeader><DialogTitle>{`${entity || person ? "编辑" : "新增"}${label}`}</DialogTitle>
        {!creatingOrganization && <DialogDescription>{person?.externally_managed ? "Entra ID" : label}</DialogDescription>}
      </DialogHeader>
      <form onSubmit={submit}>
        <FieldGroup>
          {creatingOrganization && <FieldSet className="directory-source-selection" disabled={Boolean(createdOrganization) || mutation.isPending}>
            <FieldLegend>数据来源</FieldLegend>
            <ButtonGroup className="foundry-auth-mode directory-source-choice" aria-label="数据来源">
              <button type="button" aria-pressed={source === "manual"} onClick={() => changeSource("manual")}>
                <Building2 size={15} aria-hidden="true" />
                <span><b>手动维护</b><small>在平台中添加人员和部门</small></span>
              </button>
              <button type="button" aria-pressed={source === "entra"}
                disabled={capabilities?.can_manage_connections !== true} onClick={() => changeSource("entra")}>
                <img src={entraIdIcon} width={15} height={15} alt="" aria-hidden="true" />
                <span><b>Microsoft Entra ID</b><small>
                  {capabilities?.can_manage_connections === true ? "从身份目录同步人员" : "当前角色无法配置目录连接"}
                </small></span>
              </button>
            </ButtonGroup>
          </FieldSet>}
          <div className={entity ? "directory-name-status-row" : undefined}>
            <FormInput id="directory-name" label="名称">
              <Input id="directory-name" autoFocus value={name} required maxLength={160}
                disabled={person?.externally_managed || Boolean(createdOrganization)} onChange={(event) => change(setName)(event.target.value)} />
            </FormInput>
            {entity && <Field><FieldLabel>状态</FieldLabel><MenuSelect label="状态" value={status}
              items={Object.entries(statusNames).map(([value, label]) => ({ value, label }))}
              onChange={(value) => { setStatus(value as ManagedDirectoryStatus); setDirty(true) }} /></Field>}
          </div>
          {editor.kind !== "person" && !creatingOrganization && <FormInput id="directory-code" label="编码">
            <Input id="directory-code" value={code} required maxLength={64} disabled={Boolean(createdOrganization)} pattern={"[a-zA-Z0-9][a-zA-Z0-9_\\-]*"}
              onChange={(event) => change(setCode)(event.target.value)} />
          </FormInput>}
          {!creatingOrganization && (editor.kind === "person" || editor.kind === "organization") && contactEmailField}
          {editor.kind === "person" && !person && <FormInput id="directory-password" label="登录密码">
            <Input id="directory-password" type="password" autoComplete="new-password" value={password}
              required minLength={12} maxLength={256} onChange={(event) => change(setPassword)(event.target.value)} />
          </FormInput>}
          {editor.kind === "person" && !person && <Field><FieldLabel>归属部门</FieldLabel>
            <MenuSelect label="归属部门" value={primaryDepartmentId} required
              items={units.filter((unit) => unit.kind === "department" && unit.organization_id === organizationId && unit.status === "active")
                .map((unit) => ({ value: unit.id, label: unit.name,
                  display: <span data-no-localize title={unit.name}>{unit.name}</span> }))}
              onChange={(value) => { setPrimaryDepartmentId(value); setDirty(true) }} />
          </Field>}
          {editor.kind === "person" ? <>
            <FormInput id="directory-employee" label="员工号"><Input id="directory-employee" value={employee}
              maxLength={64} onChange={(event) => change(setEmployee)(event.target.value)} /></FormInput>
            <Field><FieldLabel>菜单权限组</FieldLabel>
              <MenuGroupTags groups={menuGroups} scopes={person?.scope_menu_administrator_scopes} />
            </Field>
          </> : !creatingOrganization && descriptionField}
          {creatingOrganization && <details className="directory-source-options">
            <summary>更多信息</summary>
            <FieldGroup>{contactEmailField}{descriptionField}</FieldGroup>
          </details>}
          {creatingOrganization && source === "entra" && <FieldSet className="directory-organization-connection">
            <FieldLegend>Microsoft Entra ID 连接</FieldLegend>
            <DirectoryConnectionFields value={connection}
              onChange={(value) => { setConnection(value); setDirty(true) }}
              units={[]} nameLabel="连接名称" collapseSyncOptions disabled={mutation.isPending} />
            <p className="directory-source-help">保存连接不会自动同步。完成身份授权后，在数据来源中验证、启用，审核预览后应用。</p>
          </FieldSet>}
        </FieldGroup>
        {mutation.error && <Alert><AlertDescription>
          {createdOrganization && <p>组织已创建，Entra ID 连接未完成。</p>}
          {mutation.error.message}
        </AlertDescription></Alert>}
        <DialogFooter><Button type="button" variant="outline" onClick={close} disabled={mutation.isPending}>
          {createdOrganization ? "稍后配置" : "取消"}
        </Button>
          <Button type="submit" disabled={mutation.isPending || (Boolean(row) && !dirty)
            || (editor.kind === "person" && !person && !primaryDepartmentId)}>
            {mutation.isPending ? <RefreshCw className="spin" data-icon="inline-start" /> : <Save data-icon="inline-start" />}
            {creatingOrganization && source === "entra"
              ? createdOrganization ? "重试保存连接" : "创建组织并保存连接"
              : "保存"}
          </Button>
        </DialogFooter>
      </form>
    </DialogContent>
    {leaveDialog}
  </Dialog>
}

function PersonActionDialog({ person, action, units, onClose, onSaved }: {
  person: DirectoryPerson; action: "link" | "teams" | "status"
  units: DirectoryUnit[]; onClose: () => void; onSaved: () => void
}) {
  const [accountId, setAccountId] = useState(person.app_user_id ?? "")
  const [accountQuery, setAccountQuery] = useState(person.account_email ?? "")
  const manualTeams = person.manual_team_ids ?? (person.externally_managed ? [] : person.team_ids)
  const sourceTeams = person.source_team_ids ?? (person.externally_managed ? person.team_ids : [])
  const [teamIds, setTeamIds] = useState(manualTeams)
  const [disableAccount, setDisableAccount] = useState(false)
  const [reason, setReason] = useState("")
  const { confirmLeave, leaveDialog } = useDirectoryLeaveGuard(Boolean(reason || disableAccount || accountId !== (person.app_user_id ?? "")
    || [...teamIds].sort().join() !== [...manualTeams].sort().join()))
  const accounts = useQuery({
    queryKey: ["directory", "accounts", accountQuery],
    queryFn: () => directoryApi.accounts(accountQuery), enabled: action === "link",
  })
  const statusPreview = useQuery({
    queryKey: ["directory", "status-preview", person.id], queryFn: () => directoryApi.statusPreview(person.id),
    enabled: action === "status",
  })
  const save = useMutation({
    mutationFn: async () => {
      const common = { expected_revision: person.revision, reason }
      if (action === "link") return directoryApi.linkAccount(person.id, { ...common, app_user_id: accountId })
      if (action === "teams") return directoryApi.setTeams(person.id, { ...common, team_ids: teamIds })
      if (action === "status") return directoryApi.setStatus(person.id, {
        ...common, status: person.status === "active" ? "archived" : "active", disable_account: disableAccount,
      })
    },
    onSuccess: onSaved,
  })
  const label = { link: "关联账号", teams: "团队成员", status: "人员状态" }[action]
  const teams = units.filter((unit) => unit.kind === "team" && unit.organization_id === person.organization_id && unit.status === "active")
  const allowed = action === "link" ? Boolean(accountId)
    : action === "status" ? Boolean(statusPreview.data) : true
  const close = () => { if (!save.isPending) confirmLeave(onClose) }
  return <Dialog open onOpenChange={(open) => { if (!open) close() }}>
    <DialogContent className="directory-dialog">
      <DialogHeader><DialogTitle>{label}</DialogTitle><DialogDescription data-no-localize>{person.display_name}</DialogDescription></DialogHeader>
      <FieldGroup>
        {action === "link" && <FormInput id="directory-account-search" label="搜索登录账号">
          <Input id="directory-account-search" value={accountQuery} maxLength={200}
            onChange={(event) => { setAccountQuery(event.target.value); setAccountId("") }} />
        </FormInput>}
        {action === "link" && <Field><FieldLabel>登录账号</FieldLabel><MenuSelect label="登录账号" value={accountId}
          items={(accounts.data ?? []).map((account) => ({ value: account.id, label: `${account.display_name ?? account.email} · ${account.email}`,
            display: <span data-no-localize title={account.display_name ?? account.email}>{account.display_name ?? account.email} · {account.email}</span> }))}
          onChange={setAccountId} /></Field>}
        {action === "teams" && <FieldSet><FieldLegend>团队</FieldLegend><div className="directory-checkboxes directory-team-options">
          {teams.map((team) => <label key={team.id}><Checkbox
            checked={teamIds.includes(team.id) || sourceTeams.includes(team.id)}
            disabled={sourceTeams.includes(team.id)}
            onCheckedChange={(checked) => setTeamIds((current) => checked ? [...current, team.id] : current.filter((id) => id !== team.id))} />
            <span className="directory-team-name" data-no-localize>{team.name}</span>
            {sourceTeams.includes(team.id) && <Badge variant="outline">Entra ID</Badge>}</label>)}
          {teams.length === 0 && <span>暂无团队</span>}
        </div></FieldSet>}
        {action === "status" && <>
          <dl className="directory-status-facts">
            <div><dt>人员状态</dt><dd><Badge>{statusNames[managedDirectoryStatus(person.status)]}</Badge></dd></div>
            <div><dt>变更后</dt><dd><Badge>{person.status === "active" ? "已归档" : "启用"}</Badge></dd></div>
            <div><dt>历史预算</dt><dd>{statusPreview.data?.budgets.length ?? "--"}</dd></div>
            <div><dt>网关归属</dt><dd><Badge variant="outline">待同步</Badge></dd></div>
          </dl>
          {person.status === "active" && person.app_user_id && <label className="directory-checkbox-line">
            <Checkbox checked={disableAccount} onCheckedChange={(checked) => setDisableAccount(Boolean(checked))} />同时停用登录账号
          </label>}
        </>}
        <FormInput id="directory-action-reason" label="变更原因"><Textarea id="directory-action-reason" value={reason}
          maxLength={2000} onChange={(event) => setReason(event.target.value)} /></FormInput>
      </FieldGroup>
      {(save.error || accounts.error || statusPreview.error) && <Alert><AlertDescription>
        {(save.error || accounts.error || statusPreview.error)?.message}
      </AlertDescription></Alert>}
      <DialogFooter><Button type="button" variant="outline" disabled={save.isPending} onClick={close}>取消</Button>
        <Button type="button" disabled={!allowed || save.isPending} onClick={() => save.mutate()}><Save data-icon="inline-start" />确认</Button>
      </DialogFooter>
    </DialogContent>
    {leaveDialog}
  </Dialog>
}

function AddMembersDialog({ unit, scopeKey, onClose, onSaved }: {
  unit: DirectoryUnit; scopeKey: string; onClose: () => void; onSaved: () => void
}) {
  const [query, setQuery] = useState("")
  const [cursor, setCursor] = useState("")
  const [previous, setPrevious] = useState<string[]>([])
  const [selection, setSelection] = useState<string[]>([])
  const { confirmLeave, leaveDialog } = useDirectoryLeaveGuard(selection.length > 0)
  const people = useQuery({
    queryKey: ["directory", "member-candidates", unit.id, query, cursor, scopeKey],
    queryFn: () => directoryApi.people({ available_unit_id: unit.id, query, cursor }),
  })
  const save = useMutation({
    mutationFn: () => directoryApi.addMembers(unit.id, {
      person_ids: selection, expected_revision: unit.revision,
    }),
    onSuccess: onSaved,
  })
  const close = () => { if (!save.isPending) confirmLeave(onClose) }
  return <Dialog open onOpenChange={(open) => { if (!open) close() }}>
    <DialogContent className="directory-dialog">
      <DialogHeader><DialogTitle>添加成员</DialogTitle><DialogDescription data-no-localize>{unit.name}</DialogDescription></DialogHeader>
      <Input aria-label="搜索可添加人员" placeholder="搜索人员" value={query}
        onChange={(event) => { setQuery(event.target.value); setCursor(""); setPrevious([]) }} />
      <FieldSet><FieldLegend>组织成员</FieldLegend><div className="directory-checkboxes">
        {(people.data?.items ?? []).map((person) => <label key={person.id}>
          <Checkbox checked={selection.includes(person.id)} disabled={save.isPending}
            onCheckedChange={(checked) => setSelection((current) => checked
              ? [...current, person.id] : current.filter((id) => id !== person.id))} />
          <span data-no-localize>{person.display_name}</span><small data-no-localize>{person.contact_email ?? person.governance_user_id}</small>
        </label>)}
      </div></FieldSet>
      {people.isPending ? <Empty><EmptyTitle>正在加载</EmptyTitle></Empty>
        : people.data?.total === 0 && <Empty><EmptyTitle>暂无可添加人员</EmptyTitle></Empty>}
      {(people.error || save.error) && <Alert><AlertDescription>{(people.error || save.error)?.message}</AlertDescription></Alert>}
      <div className="directory-pagination">
        <Button variant="outline" size="icon-sm" aria-label="上一页" title="上一页" disabled={!previous.length}
          onClick={() => { setCursor(previous.at(-1) ?? ""); setPrevious((values) => values.slice(0, -1)) }}><ChevronLeft /></Button>
        <Button variant="outline" size="icon-sm" aria-label="下一页" title="下一页" disabled={!people.data?.next_cursor}
          onClick={() => { setPrevious((values) => [...values, cursor]); setCursor(people.data?.next_cursor ?? "") }}><ChevronRight /></Button>
      </div>
      <DialogFooter><Button variant="outline" disabled={save.isPending} onClick={close}>取消</Button>
        <Button disabled={!selection.length || save.isPending} onClick={() => save.mutate()}><Plus data-icon="inline-start" />添加</Button>
      </DialogFooter>
    </DialogContent>
    {leaveDialog}
  </Dialog>
}

function ScopeAdministrators({ scope, kind, owner, scopeKey, onSaved }: {
  scope: DirectoryOrganization | DirectoryUnit; kind: AdministratorScopeKind
  owner: boolean; scopeKey: string; onSaved: () => void
}) {
  const organizationId = kind === "organization" ? scope.id : (scope as DirectoryUnit).organization_id
  const departmentId = kind === "department" ? scope.id : kind === "team" ? (scope as DirectoryUnit).parent_unit_id ?? "" : ""
  const title = menuPermissionGroupNames[`${kind}_admin` as MenuPermissionGroup]
  const existing = useQuery({
    queryKey: ["directory", "administrators", kind, scope.id, scopeKey],
    queryFn: () => directoryApi.menuAdministrators(kind, scope.id),
  })
  const [selection, setSelection] = useState<string[] | null>(null)
  const [query, setQuery] = useState("")
  const [cursor, setCursor] = useState("")
  const [previous, setPrevious] = useState<string[]>([])
  const people = useQuery({
    queryKey: ["directory", "administrator-candidates", kind, scope.id, query, cursor, scopeKey],
    queryFn: () => directoryApi.people({
      organization_id: organizationId, ...(kind === "department" && departmentId ? { department_id: departmentId } : {}),
      ...(kind === "team" ? { team_id: scope.id } : {}), status: "active", query, cursor,
    }),
  })
  const { leaveDialog } = useDirectoryLeaveGuard(selection !== null)
  const selected = selection ?? existing.data?.map((row) => row.app_user_id) ?? []
  const save = useMutation({
    mutationFn: () => {
      const value = { account_ids: selected, expected_revision: scope.revision }
      return directoryApi.setMenuAdministrators(kind, scope.id, value)
    },
    onSuccess: () => { setSelection(null); onSaved() },
  })
  const candidates = (people.data?.items ?? []).filter((person) => person.app_user_id && person.account_enabled
    && !person.manual_disabled && !person.source_disabled)
  const administratorsPending = existing.isPending || people.isPending
  return <div className="directory-admins">
    {leaveDialog}
    <div className="directory-toolbar"><label className="people-search directory-search"><Search size={14} aria-hidden />
      <Input aria-label="搜索管理员候选人" placeholder="搜索人员" value={query}
        onChange={(event) => { setQuery(event.target.value); setCursor(""); setPrevious([]) }} />
    </label></div>
    <div className="directory-admin-panel">
      <FieldSet className="directory-admin-fields"><FieldLegend>{title}</FieldLegend>
        {existing.error && <Alert><AlertDescription>{existing.error.message}</AlertDescription></Alert>}
        <div className="directory-checkboxes directory-admin-list" aria-busy={administratorsPending}>
          {administratorsPending ? <DirectoryListSkeleton /> : <>
          {candidates.map((person) => <label key={person.id} className="directory-admin-row"><Checkbox
            checked={selected.includes(person.app_user_id!)} disabled={!owner || existing.isPending || Boolean(existing.error)}
            onCheckedChange={(checked) => setSelection(checked ? [...selected, person.app_user_id!] : selected.filter((id) => id !== person.app_user_id))} />
            <span className="directory-admin-identity"><strong data-no-localize title={person.display_name}>{person.display_name}</strong>
              <small data-no-localize title={person.account_email ?? undefined}>{person.account_email}</small></span>
          </label>)}
          {(existing.data ?? []).filter((admin) => !candidates.some((person) => person.app_user_id === admin.app_user_id)).map((admin) =>
            <label key={admin.id} className="directory-existing-admin directory-admin-row">
              <Checkbox checked={selected.includes(admin.app_user_id)} disabled={!owner || existing.isPending || Boolean(existing.error)}
                onCheckedChange={(checked) => setSelection(checked ? [...selected, admin.app_user_id] : selected.filter((id) => id !== admin.app_user_id))} />
              <Shield /><span className="directory-admin-identity"><strong data-no-localize title={admin.display_name ?? admin.email}>{admin.display_name ?? admin.email}</strong>
                <small data-no-localize title={admin.email}>{admin.email}</small></span></label>,
          )}
          </>}
        </div>
        {!administratorsPending && candidates.length === 0 && <Empty><EmptyTitle>暂无已关联账号的人员</EmptyTitle></Empty>}
        {people.error && <Alert><AlertDescription>{people.error.message}</AlertDescription></Alert>}
      </FieldSet>
      {save.error && <Alert><AlertDescription>{save.error.message}</AlertDescription></Alert>}
      <div className="directory-pagination directory-admin-footer">
        <div className="directory-admin-pagination">
          <Button variant="outline" size="icon-sm" aria-label="上一页" title="上一页" disabled={!previous.length}
            onClick={() => { setCursor(previous.at(-1) ?? ""); setPrevious((values) => values.slice(0, -1)) }}><ChevronLeft /></Button>
          <Button variant="outline" size="icon-sm" aria-label="下一页" title="下一页" disabled={!people.data?.next_cursor}
            onClick={() => { setPrevious((values) => [...values, cursor]); setCursor(people.data?.next_cursor ?? "") }}><ChevronRight /></Button>
        </div>
        {owner && <Button size="sm" disabled={selection === null || save.isPending || existing.isPending || Boolean(existing.error)} onClick={() => save.mutate()}>
          <Save data-icon="inline-start" />保存
        </Button>}
      </div>
    </div>
  </div>
}

export function OrganizationManagementPage({
  onToggleSidebar, capabilities, capabilitiesError,
}: {
  onToggleSidebar: () => void; capabilities: DirectoryCapabilities | undefined
  capabilitiesError?: Error | null
}) {
  const { user, refreshProfile } = useAuth()
  const { locale } = useLocale()
  const { timezone } = useTimezone()
  const labelId = useId()
  const queryClient = useQueryClient()
  const [organizationId, setOrganizationId] = useState(() => new URLSearchParams(location.search).get("directory_org") ?? "")
  const [unitId, setUnitId] = useState(() => new URLSearchParams(location.search).get("directory_unit") ?? "")
  const [query, setQuery] = useState("")
  const [debouncedQuery, setDebouncedQuery] = useState("")
  const [status, setStatus] = useState<ManagedDirectoryStatus | "all">("all")
  const [hideArchived, setHideArchived] = useState(true)
  const [expandedOrganizations, setExpandedOrganizations] = useState<Record<string, boolean>>({})
  const [cursor, setCursor] = useState("")
  const [previousCursors, setPreviousCursors] = useState<string[]>([])
  const [editor, setEditor] = useState<Editor | null>(null)
  const [action, setAction] = useState<{ person: DirectoryPerson; action: "link" | "teams" | "status" } | null>(null)
  const [addingMembers, setAddingMembers] = useState(false)
  const [invitationPeople, setInvitationPeople] = useState<DirectoryPerson[] | null>(null)
  const [tab, setTab] = useState("people")
  const canRead = capabilities?.can_read === true
  const owner = capabilities?.can_manage_organizations === true
  const scope = [user?.id, user?.directory_scope_key ?? "global"]
  const organizations = useQuery({
    queryKey: ["directory", "organizations", ...scope], queryFn: directoryApi.organizations,
    enabled: canRead,
  })
  const connections = useQuery({
    queryKey: ["directory", "connections", ...scope],
    queryFn: directoryApi.connections,
    enabled: canRead && capabilities?.can_manage_connections === true,
  })
  const sortedOrganizations = useMemo(() => sortDirectoryNodes(organizations.data ?? [], locale),
    [organizations.data, locale])
  const visibleOrganizations = visibleDirectoryOrganizations(sortedOrganizations, hideArchived)
  const effectiveOrgId = directoryOrganizationSelection(sortedOrganizations, organizationId, hideArchived)
  const organization = organizations.data?.find((row) => row.id === effectiveOrgId)
  const expandedRows = visibleOrganizations.filter(row => expandedOrganizations[row.id] ?? row.id === effectiveOrgId)
  const treeQueries = useQueries({ queries: expandedRows.map(row => ({
    queryKey: ["directory", "units", row.id, ...scope],
    queryFn: () => directoryApi.units(row.id), enabled: canRead,
  })) })
  const treeUnits = new Map(expandedRows.map((row, index) => [row.id,
    visibleDirectoryUnits(sortDirectoryNodes(treeQueries[index].data ?? [], locale), hideArchived),
  ]))
  const treePending = new Map(expandedRows.map((row, index) => [row.id, treeQueries[index].isPending]))
  const units = useQuery({
    queryKey: ["directory", "units", effectiveOrgId, ...scope],
    queryFn: () => directoryApi.units(effectiveOrgId), enabled: canRead && Boolean(organization),
  })
  const sortedUnits = useMemo(() => sortDirectoryNodes(units.data ?? [], locale), [units.data, locale])
  const visibleUnits = visibleDirectoryUnits(sortedUnits, hideArchived)
  const effectiveUnitId = effectiveOrgId !== organizationId && organizationId ? ""
    : directoryUnitSelection(units.data ?? [], unitId, hideArchived)
  const selectedUnit = visibleUnits.find((row) => row.id === effectiveUnitId)
  const departmentId = selectedUnit?.kind === "department" ? selectedUnit.id : selectedUnit?.parent_unit_id ?? ""
  const department = units.data?.find((row) => row.id === departmentId)
  const teamId = selectedUnit?.kind === "team" ? selectedUnit.id : undefined
  const people = useQuery({
    queryKey: ["directory", "people", effectiveOrgId, departmentId, teamId, debouncedQuery, status, cursor, ...scope],
    queryFn: () => directoryApi.people({
      organization_id: effectiveOrgId,
      ...(!teamId && departmentId ? { department_id: departmentId } : {}),
      ...(teamId ? { team_id: teamId } : {}), query: debouncedQuery,
      ...(status !== "all" ? { status } : {}), ...(cursor ? { cursor } : {}),
    }),
    enabled: canRead && Boolean(organization) && (!effectiveUnitId || Boolean(selectedUnit)) && tab === "people",
  })
  const peoplePending = people.isPending || units.isPending
  const audit = useQuery({
    queryKey: ["directory", "audit", departmentId, ...scope],
    queryFn: () => directoryApi.audit(departmentId || undefined),
    enabled: canRead && tab === "audit",
  })
  useEffect(() => {
    const timer = setTimeout(() => setDebouncedQuery(query), 250)
    return () => clearTimeout(timer)
  }, [query])
  useEffect(() => { setCursor(""); setPreviousCursors([]) }, [unitId, effectiveOrgId, debouncedQuery, status])
  useEffect(() => {
    if (!organizations.data) return
    if (organizationId && effectiveOrgId !== organizationId) {
      setOrganizationId(effectiveOrgId); setUnitId(""); setTab("people")
    } else if (units.data && effectiveUnitId !== unitId) {
      setUnitId(effectiveUnitId); setTab("people")
    }
  }, [organizations.data, units.data, organizationId, effectiveOrgId, unitId, effectiveUnitId])
  useEffect(() => {
    const url = new URL(location.href)
    if (organizationId) url.searchParams.set("directory_org", organizationId); else url.searchParams.delete("directory_org")
    if (unitId) url.searchParams.set("directory_unit", unitId); else url.searchParams.delete("directory_unit")
    history.replaceState(null, "", url)
    window.dispatchEvent(new Event(FINOPS_NAVIGATE_EVENT))
  }, [organizationId, unitId])
  const changed = async () => {
    setEditor(null); setAction(null); setAddingMembers(false)
    await refreshProfile()
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["directory"] }),
      queryClient.invalidateQueries({ queryKey: ["reference", "enterprise-entities"] }),
      queryClient.invalidateQueries({ queryKey: ["reference", "enterprise-query-entities"] }),
      queryClient.invalidateQueries({ queryKey: ["finops"] }),
      queryClient.invalidateQueries({ queryKey: ["user-settings"] }),
    ])
  }
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["directory"] })
  const localCapabilities = capabilities?.department_capabilities?.[departmentId] ?? []
  const editPeople = owner || localCapabilities.includes("directory.edit_people")
  const editTeams = owner || localCapabilities.includes("directory.edit_teams")
  const selectOrganization = (id: string) => {
    confirmDirectoryLeave(() => {
      setExpandedOrganizations(current => ({
        ...current, [id]: !(current[id] ?? id === effectiveOrgId),
      }))
      setOrganizationId(id); setUnitId(""); setTab("people")
    })
  }
  const selectUnit = (orgId: string, id: string) => {
    confirmDirectoryLeave(() => { setOrganizationId(orgId); setUnitId(id); setTab("people") })
  }
  const error = organizations.error || units.error || people.error || audit.error || connections.error
  const missing = organizations.data && organizationId && !organization
    || units.data && effectiveUnitId && !selectedUnit
  return <div className="finops-workspace directory-workspace">
    <header className="finops-header"><div>
      <Button variant="ghost" size="icon-sm" className="finops-sidebar-trigger" aria-label="切换导航栏" title="切换导航栏" onClick={onToggleSidebar}><PanelLeft /></Button>
      <span className="finops-header-icon"><FolderTree size={17} aria-hidden="true" /></span><h1>组织管理</h1>
    </div><Button variant="ghost" size="icon-sm" aria-label="刷新组织信息" title="刷新组织信息" onClick={() => void refresh()}><RefreshCw /></Button></header>
    {!capabilities && capabilitiesError ? <Empty>
      <EmptyTitle>{capabilitiesError.message}</EmptyTitle>
      <Button variant="outline" onClick={() => void refresh()}>重试</Button>
    </Empty> : capabilities && !canRead ? <Empty>
      <EmptyTitle>{capabilities.available === false ? "组织目录尚未启用" : "无组织管理权限"}</EmptyTitle>
      {capabilities.available === false && <EmptyContent>
        <p>请部署管理员按安装或升级流程完成数据库目录初始化并启用 <code className="directory-inline-code" data-no-localize>ORGANIZATION_MANAGEMENT_ENABLED</code>，之后使用平台管理员账号接入 Entra ID；不要仅修改开关绕过初始化。</p>
      </EmptyContent>}
    </Empty>
      : <div className="directory-layout">
        <aside className="directory-tree" aria-label="组织目录">
          <div className="directory-tree-heading"><strong>组织目录</strong>{owner && <Button variant="ghost" size="icon-sm"
            aria-label="新增组织" title="新增组织" onClick={() => setEditor({ kind: "organization" })}><Plus /></Button>}</div>
          <div className="directory-tree-nodes">
            {!capabilities || organizations.isPending ? <DirectoryTreeSkeleton /> : visibleOrganizations.map((org) => {
              const expanded = expandedOrganizations[org.id] ?? org.id === effectiveOrgId
              const visibleUnits = treeUnits.get(org.id) ?? []
              return <div key={org.id} className="directory-tree-group">
              <button type="button" className={cn("directory-organization-row", effectiveOrgId === org.id && !effectiveUnitId && "selected")}
                onClick={() => selectOrganization(org.id)} aria-expanded={expanded}
                aria-controls={`directory-children-${org.id}`}>
                <span className="directory-tree-node"><Building2 /><span data-no-localize title={org.name}>{org.name}</span>
                  {org.status !== "active" && <Badge variant="outline">{statusNames[managedDirectoryStatus(org.status)]}</Badge>}
                </span>
                <span className="directory-organization-toggle" data-expanded={expanded} aria-hidden="true">
                  <ChevronRight size={16} aria-hidden="true" />
                </span>
              </button>
              <div id={`directory-children-${org.id}`} className="directory-tree-group" hidden={!expanded}>
              {expanded && (treePending.get(org.id) ? <DirectoryTreeSkeleton childrenOnly />
                : visibleUnits.filter((unit) => unit.kind === "department").map((unit) => <div key={unit.id} className="directory-tree-group">
                <button type="button" className={cn("directory-tree-node directory-tree-department", effectiveUnitId === unit.id && "selected")}
                  onClick={() => selectUnit(org.id, unit.id)}><Users /><span data-no-localize title={unit.name}>{unit.name}</span>
                  {unit.status !== "active" && <Badge variant="outline">{statusNames[managedDirectoryStatus(unit.status)]}</Badge>}
                </button>
                {visibleUnits.filter((team) => team.parent_unit_id === unit.id).map((team) => <button type="button" key={team.id}
                  className={cn("directory-tree-node directory-tree-team", effectiveUnitId === team.id && "selected")}
                  onClick={() => selectUnit(org.id, team.id)}><UserRound /><span data-no-localize title={team.name}>{team.name}</span>
                  {team.status !== "active" && <Badge variant="outline">{statusNames[managedDirectoryStatus(team.status)]}</Badge>}
                </button>)}
              </div>))}
              </div>
            </div>})}
            {organizations.data && visibleOrganizations.length === 0 && <Empty><EmptyTitle>暂无组织</EmptyTitle></Empty>}
          </div>
          <label className="directory-tree-filter"><span id="directory-hide-archived-label">隐藏已归档</span><Switch
            aria-label="隐藏已归档" aria-labelledby="directory-hide-archived-label"
            checked={hideArchived} onCheckedChange={(checked) => {
              confirmDirectoryLeave(() => setHideArchived(Boolean(checked)))
            }} /></label>
        </aside>
        <section className="directory-main">
          {error && <Alert><AlertDescription>{error.message}</AlertDescription><Button variant="outline" size="sm" onClick={() => void refresh()}>重试</Button></Alert>}
          {!capabilities || organizations.isPending || Boolean(unitId && units.isPending) ? <DirectoryContentSkeleton />
            : missing ? <Empty><EmptyTitle>当前组织或部门不可访问</EmptyTitle></Empty> : !organization ? <Empty>
            <EmptyTitle>暂无组织</EmptyTitle>
            {owner && <EmptyContent><Button onClick={() => setEditor({ kind: "organization" })}><Plus data-icon="inline-start" />创建组织</Button></EmptyContent>}
          </Empty> : <>
            <div className="directory-context-heading"><div><h2 data-no-localize>{selectedUnit?.name ?? organization.name}</h2>
              {!selectedUnit && capabilities.can_manage_connections && connections.data && (
                connections.data.some((item) => item.organization_id === organization.id)
                  ? connections.data.filter((item) => item.organization_id === organization.id).map((item) =>
                    <Tooltip.Provider key={item.id} delay={200} closeDelay={100}><Tooltip.Root>
                    <Tooltip.Trigger render={<Badge className="directory-source-badge" variant="outline" />}>
                      <img src={entraIdIcon} width={14} height={14} alt="" aria-hidden="true" /><span>Microsoft Entra ID</span>
                      <span>{!item.enabled ? "未启用" : item.validated_revision !== item.revision
                        ? "未验证" : item.last_success_at ? "已同步" : "尚未同步"}</span>
                    </Tooltip.Trigger>
                    <Tooltip.Portal><Tooltip.Positioner side="top" sideOffset={6} className="field-help-positioner">
                      <Tooltip.Popup className="field-help-popup" data-no-localize title={item.name}>{item.name}</Tooltip.Popup>
                    </Tooltip.Positioner></Tooltip.Portal>
                    </Tooltip.Root></Tooltip.Provider>)
                  : <Badge variant="outline">未接入外部目录</Badge>
              )}
              {managedDirectoryStatus(selectedUnit?.status ?? organization.status) === "archived" &&
                <Badge variant="outline">已归档</Badge>}
            </div><div>
              {canAccessMenu(user, "budgets") && <Button variant="outline" size="sm" onClick={() => navigateOrganizationPage({
                page: "budgets", organizationId: organization.id, unitId: selectedUnit?.id,
              })}><WalletCards data-icon="inline-start" />{selectedUnit?.kind === "team" ? "查看成员预算" : "查看预算"}</Button>}
              {(owner || selectedUnit?.kind === "team" && editTeams) && <Button variant="outline" size="sm" onClick={() => setEditor({
                kind: selectedUnit?.kind ?? "organization", row: selectedUnit ?? organization,
              })}><Pencil data-icon="inline-start" />编辑</Button>}
              {owner && !selectedUnit && <Button variant="outline" size="sm" onClick={() => setEditor({ kind: "department" })}><Plus data-icon="inline-start" />新增部门</Button>}
              {selectedUnit?.kind === "department" && editTeams &&
                <Button variant="outline" size="sm" onClick={() => setEditor({ kind: "team" })}><Plus data-icon="inline-start" />新增团队</Button>}
            </div></div>
            <Tabs value={tab} onValueChange={(value) => confirmDirectoryLeave(() => setTab(String(value)))}>
              <TabsPrimitive.List aria-label="组织管理"
                render={<ButtonGroup className="model-tabs usage-metric-segment directory-tabs" />}>
                <TabsPrimitive.Tab value="people" className={tab === "people" ? "active" : ""}>人员</TabsPrimitive.Tab>
                {owner && <TabsPrimitive.Tab value="administrators" className={tab === "administrators" ? "active" : ""}>管理员</TabsPrimitive.Tab>}
                <TabsPrimitive.Tab value="audit" className={tab === "audit" ? "active" : ""}>变更记录</TabsPrimitive.Tab>
                {owner && <TabsPrimitive.Tab value="sync" className={tab === "sync" ? "active" : ""}>数据来源</TabsPrimitive.Tab>}
              </TabsPrimitive.List>
              <TabsContent value="people">
                <div className="directory-toolbar"><label className="people-search directory-search"><Search size={14} aria-hidden />
                  <Input aria-label="搜索人员" placeholder="搜索人员" value={query}
                    onChange={(event) => setQuery(event.target.value)} /></label>
                  <MenuSelect label="人员状态" value={status} items={[{ value: "all", label: "全部状态" },
                    ...Object.entries(statusNames).map(([value, label]) => ({ value, label }))]}
                    onChange={(value) => setStatus(value as ManagedDirectoryStatus | "all")} />
                  <span className="directory-count">{peoplePending
                    ? <i className="infrastructure-skeleton-line directory-skeleton directory-skeleton-badge" aria-hidden="true" />
                    : `${people.data?.total ?? "--"} 人`}</span>
                  {!selectedUnit && owner && <Button variant="outline" size="sm" onClick={() => setEditor({ kind: "person" })}><Plus data-icon="inline-start" />新增人员</Button>}
                  {selectedUnit && editPeople && <Button variant="outline" size="sm" onClick={() => setAddingMembers(true)}><Plus data-icon="inline-start" />添加成员</Button>}
                  {capabilities?.can_invite_people && <Button variant="outline" size="sm"
                    disabled={peoplePending || !people.data?.items.some(canInvitePerson)}
                    onClick={() => { if (people.data) setInvitationPeople(people.data.items) }}>
                    <Mail data-icon="inline-start" />发送注册邀请
                  </Button>}
                </div>
                <div className="directory-people-panel" aria-busy={peoplePending}>
                {peoplePending && <span className="sr-only" role="status">正在加载</span>}
                <div className="directory-table-scroll"><ResizableTable className="directory-table directory-people-table" minWidths={peopleColumnMinWidths} resizeAtAllWidths>
                  <caption className="sr-only">组织人员</caption><thead><tr>
                    <th><span title="人员">人员</span></th><th><span title="部门 / 团队">部门 / 团队</span></th><th><span title="菜单权限组">菜单权限组</span></th>
                    <th><span title="账号">账号</span></th><th><span title="来源">来源</span></th><th><span title="状态">状态</span></th><th><span title="操作">操作</span></th>
                  </tr></thead>
                  <tbody>{peoplePending ? <DirectorySkeletonRows columns={peopleColumnMinWidths.length} /> : (people.data?.items ?? []).map((person) => <tr key={person.id}>
                    <td><strong id={`${labelId}-name-${person.id}`} data-no-localize title={person.display_name}>{person.display_name}</strong><small data-no-localize title={person.governance_user_id}>{person.governance_user_id}</small>
                      {person.employee_number && <small data-no-localize>{person.employee_number}</small>}</td>
                    <td><span data-no-localize title={person.department_name ?? undefined}>{person.department_name ?? "--"}</span><small data-no-localize>{person.team_ids.map((id) => units.data?.find((unit) => unit.id === id)?.name).filter(Boolean).join("、") || "--"}</small></td>
                    <td><MenuGroupTags groups={person.scope_menu_permission_groups ?? ["user"]}
                      scopes={person.scope_menu_administrator_scopes} /></td>
                    <td><span data-no-localize title={person.account_email ?? undefined}>{person.account_email ?? "--"}</span>
                      <small title={person.account_link_state === "awaiting_sign_in" ? "首次使用 Microsoft 登录后自动关联，无需管理员逐个操作。" : undefined}>
                        {person.app_user_id ? person.account_enabled ? "已启用" : "已停用"
                          : person.registration_status === "pending" ? "待注册"
                          : person.account_link_state === "awaiting_sign_in" ? "等待 Microsoft 登录" : "未关联"}
                      </small>
                      {person.invitation_mail_status === "failed" && !person.app_user_id &&
                        <small className="login-error">发送未确认</small>}
                      {person.invitation_mail_status === "pending" && !person.app_user_id &&
                        <small>发送待确认</small>}
                      {person.invitation_mail_status === "sent" && !person.app_user_id &&
                        <small>邀请已发送</small>}
                    </td>
                    <td><Badge className={person.externally_managed ? "directory-source-badge" : undefined} variant="outline">{person.externally_managed ? <><img src={entraIdIcon} width={14} height={14} alt="" aria-hidden="true" />Entra ID</> : "本地"}</Badge></td>
                    <td><Badge className="directory-person-status" variant={person.status === "active" && !person.source_disabled ? "secondary" : "outline"}>
                      {person.source_disabled ? "来源已停用" : statusNames[managedDirectoryStatus(person.status)]}</Badge></td>
                    <td>{(owner || (person.department_id && capabilities?.department_capabilities?.[person.department_id]?.includes("directory.edit_people"))) && <><span id={`${labelId}-action-${person.id}`} className="sr-only">操作</span><DropdownMenu><DropdownMenuTrigger render={<Button variant="ghost" size="icon-sm" className="directory-person-trigger"
                      aria-labelledby={`${labelId}-action-${person.id} ${labelId}-name-${person.id}`} title="人员操作" />}><Ellipsis /></DropdownMenuTrigger>
                      <DropdownMenuContent align="end" className="directory-person-menu"><DropdownMenuGroup>
                        <DropdownMenuItem onClick={() => setEditor({ kind: "person", row: person })}><Pencil />编辑</DropdownMenuItem>
                        <DropdownMenuItem onClick={() => setAction({ person, action: "teams" })}><Users />团队成员</DropdownMenuItem>
                        {owner && <>
                          {capabilities?.can_invite_people && canInvitePerson(person) &&
                            <DropdownMenuItem onClick={() => setInvitationPeople([person])}>
                              <Mail />{person.registration_status === "pending" ? "重新发送邀请" : "发送注册邀请"}
                            </DropdownMenuItem>}
                          <DropdownMenuItem onClick={() => setAction({ person, action: "link" })}><Link2 />关联账号</DropdownMenuItem>
                          <DropdownMenuItem onClick={() => setAction({ person, action: "status" })}><Shield />人员状态</DropdownMenuItem>
                        </>}
                      </DropdownMenuGroup></DropdownMenuContent>
                    </DropdownMenu></>}</td>
                  </tr>)}</tbody>
                </ResizableTable></div>
                {people.data?.total === 0 && <Empty className="directory-empty"><Users size={24} aria-hidden /><EmptyTitle>暂无人员</EmptyTitle></Empty>}
                <div className="directory-pagination"><span>{peoplePending
                  ? <i className="infrastructure-skeleton-line directory-skeleton directory-skeleton-summary" aria-hidden="true" />
                  : `显示 ${cursor ? Number(cursor) + 1 : people.data?.total ? 1 : 0}–${Number(cursor || 0) + (people.data?.items.length ?? 0)}，共 ${people.data?.total ?? 0} 人`}</span>
                  <Button variant="outline" size="icon-sm" aria-label="上一页" title="上一页" disabled={previousCursors.length === 0}
                    onClick={() => { setCursor(previousCursors.at(-1) ?? ""); setPreviousCursors((current) => current.slice(0, -1)) }}><ChevronLeft /></Button>
                  <Button variant="outline" size="icon-sm" aria-label="下一页" title="下一页" disabled={!people.data?.next_cursor}
                    onClick={() => { setPreviousCursors((current) => [...current, cursor]); setCursor(people.data?.next_cursor ?? "") }}><ChevronRight /></Button>
                </div>
                </div>
              </TabsContent>
              {owner && <TabsContent value="administrators"><ScopeAdministrators key={selectedUnit?.id ?? organization.id}
                scope={selectedUnit ?? organization} kind={selectedUnit?.kind ?? "organization"}
                scopeKey={scope.join(":")} owner={owner} onSaved={() => void changed()} /></TabsContent>}
              {owner && tab === "sync" && <TabsContent value="sync"><DirectorySyncPanel
                key={effectiveOrgId} organization={organization} units={units.data ?? []}
                capabilities={capabilities} onSaved={changed} /></TabsContent>}
              <TabsContent value="audit"><div className="directory-audit-list" aria-busy={audit.isPending}>
                {audit.isPending ? <DirectoryListSkeleton /> : audit.data?.length === 0 ? <Empty><EmptyTitle>暂无变更记录</EmptyTitle></Empty>
                  : <div className="gateway-release-timeline directory-audit-timeline">{(audit.data ?? []).map((event) => <div key={event.id}>
                    <i aria-hidden="true" /><span><b>{actionNames[event.action] ?? event.action}</b>
                      <small className="directory-audit-meta"><time data-no-localize>{new Intl.DateTimeFormat(getIntlLocale(), {
                        dateStyle: "medium", timeStyle: "short", timeZone: timezone,
                      }).format(new Date(event.changed_at))}</time><span data-no-localize title={event.actor_label}>{"· "}{event.actor_label}</span>
                        <span className="directory-audit-reason" data-no-localize title={event.reason || event.source}>{event.reason || event.source}</span>
                      </small>
                    </span>
                  </div>)}</div>}
              </div></TabsContent>
            </Tabs>
          </>}
        </section>
      </div>}
    {editor && <DirectoryEditor key={`${editor.kind}-${editor.row?.id ?? "new"}`} editor={editor}
      organizationId={effectiveOrgId} departmentId={departmentId} units={units.data ?? []}
      capabilities={capabilities} onClose={() => setEditor(null)} onSaved={(id, openSources) => {
        if (editor.kind === "organization" && !editor.row) {
          setOrganizationId(id); setUnitId("")
          if (openSources) setTab("sync")
        }
        if (editor.kind === "department" && !editor.row) setUnitId(id)
        void changed()
      }} />}
    {action && <PersonActionDialog key={`${action.person.id}-${action.action}`} {...action}
      units={units.data ?? []} onClose={() => setAction(null)} onSaved={() => void changed()} />}
    {addingMembers && selectedUnit && <AddMembersDialog key={selectedUnit.id} unit={selectedUnit}
      scopeKey={scope.join(":")} onClose={() => setAddingMembers(false)} onSaved={() => void changed()} />}
    {invitationPeople && <UserInvitationDialog people={invitationPeople}
      onClose={() => setInvitationPeople(null)} onSent={() => void refresh()} />}
  </div>
}
