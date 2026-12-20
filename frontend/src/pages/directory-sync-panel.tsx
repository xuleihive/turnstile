import { useEffect, useMemo, useState, type FormEvent } from "react"
import { useMutation, useQuery } from "@tanstack/react-query"
import { Check, ChevronLeft, ChevronRight, CircleHelp, Copy, Link2, Pencil, Plus, RefreshCw, Save, ShieldCheck, Trash2, X } from "lucide-react"
import {
  directoryApi, type DirectoryCapabilities, type DirectoryConnection, type DirectoryGroupMapping,
  type DirectoryOrganization, type DirectorySyncChange, type DirectorySyncJob, type DirectoryUnit,
  directoryConnectionDraft, directoryConnectionWrite, type DirectoryConnectionDraft,
} from "../data-sources/apim/api/organization-management"
import {
  confirmDirectoryLeave, DirectoryListSkeleton, DirectorySelect, DirectorySkeletonRows,
  useDirectoryLeaveGuard,
} from "../components/directory-controls"
import { useAuth } from "../providers/auth-provider"
import { Button } from "../components/ui/button"
import { MicrosoftLogo } from "../components/brand-logos"
import { SampleCodeBlock } from "../components/finops/application-client-quickstart"
import { directorySetupScript, type DirectorySetupLanguage } from "../lib/directory-setup-scripts"
import { Input } from "../components/ui/input"
import { Checkbox } from "../components/ui/checkbox"
import { Field, FieldGroup, FieldLabel, FieldSet } from "../components/ui/field"
import { Alert, AlertDescription } from "../components/ui/alert"
import { Badge } from "../components/ui/badge"
import { Empty, EmptyTitle } from "../components/ui/empty"
import { ResizableTable } from "../components/ui/resizable-table"
import {
  Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "../components/ui/dialog"

const jobNames: Record<DirectorySyncJob["status"], string> = {
  queued: "已排队", running: "正在读取", awaiting_review: "待审核", applying: "正在应用",
  succeeded: "已完成", failed: "失败", cancelled: "已取消", conflicted: "版本冲突",
}
const decisionNames: Record<string, string> = {
  create: "新增", update: "更新", conflict: "冲突", ignored: "忽略", missing: "来源缺失",
}
const syncColumnMinWidths = [180, 100, 160, 180] as const
const conflictNames: Record<string, string> = {
  explicit_person_binding_required: "需要明确关联人员",
  login_identity_conflict: "登录账号归属冲突，需要明确关联人员",
  multiple_primary_departments: "存在多个主部门",
  governance_identity_missing: "缺少有效人员标识",
  department_change_requires_transfer: "保留现有主计费部门，需另行处理",
  identity_owned_by_another_connection: "身份已属于其他连接",
  incomplete_profile: "来源资料不完整",
  inactive_mapping: "映射单位已停用",
  source_department_missing: "来源缺少部门信息",
  source_department_invalid: "来源部门信息无效",
}

function connectionValue(connection: DirectoryConnection) {
  return {
    organization_id: connection.organization_id, name: connection.name, cloud: connection.cloud,
    tenant_id: connection.tenant_id, client_id: connection.client_id,
    authentication_mode: connection.authentication_mode, scope: connection.scope,
    default_department_id: connection.default_department_id, include_guests: connection.include_guests,
    enabled: connection.enabled, sync_interval_minutes: connection.sync_interval_minutes,
    expected_revision: connection.revision,
  }
}

function ManagedIdentitySetup({ cloud, scope, disabled = false }: {
  cloud: DirectoryConnection["cloud"]; scope: DirectoryConnection["scope"]; disabled?: boolean
}) {
  const [open, setOpen] = useState(false)
  const [step, setStep] = useState(0)
  const [scriptLanguage, setScriptLanguage] = useState<DirectorySetupLanguage>("powershell")
  const grantCommand = directorySetupScript(scriptLanguage, cloud, scope)
  const scriptTools = scriptLanguage === "powershell" ? ["PowerShell", "Microsoft.Graph.Applications"]
    : scriptLanguage === "bash" ? ["Bash", "Azure CLI", "jq"] : ["Python 3", "Azure CLI"]
  const steps = [
    { label: "租户信息", content: <>
      <p>在 Azure 门户的“Microsoft Entra ID → 概述”复制部署所在租户的租户 ID；不要使用订阅 ID 或应用 Client ID。</p>
      <dl className="runtime-diagnostic-facts"><div><dt>Tenant ID</dt><dd><code data-no-localize>{"<TENANT_ID>"}</code></dd></div></dl>
    </> },
    { label: "托管身份", content: <>
      <p>在 Azure 门户打开 Turnstile API（App Service）和 Publisher（Function App），分别进入“标识 → 系统分配”，开启并保存，记录两个对象 ID。标准 Azure 部署会创建这些身份；已有身份不要关闭重建。</p>
      <dl className="runtime-diagnostic-facts">
        <div><dt>API</dt><dd><code data-no-localize>{"<API_OBJECT_ID>"}</code></dd></div>
        <div><dt>Publisher</dt><dd><code data-no-localize>{"<PUBLISHER_OBJECT_ID>"}</code></dd></div>
      </dl>
      <Button variant="outline" size="sm" className="directory-doc-button" nativeButton={false}
        render={<a href="https://learn.microsoft.com/azure/app-service/overview-managed-identity" target="_blank" rel="noreferrer" />}>
        <MicrosoftLogo size={14} />Azure 托管身份设置文档
      </Button>
    </> },
    { label: "Graph 授权", content: <>
      <p>由该租户的特权角色管理员或全局管理员执行下方 Graph 授权命令。API 负责验证，Publisher 负责同步，两个身份都需要授权；Azure 订阅角色不能代替 Graph 应用权限。</p>
      <p>选择适合你的脚本版本，在 Azure Cloud Shell 或本机终端执行。此命令需要租户管理员授权，不在浏览器内运行。</p>
      <dl className="runtime-diagnostic-facts"><div><dt>所需权限</dt><dd>
        <code data-no-localize>User.Read.All</code>
        {scope === "selected_groups" && <> · <code data-no-localize>GroupMember.Read.All</code></>}
      </dd></div></dl>
      <details className="runtime-diagnostic-access">
        <summary>Graph 授权命令（在你自己的环境执行）</summary>
        <p>将三个占位符替换为你自己的租户 ID、API 对象 ID 和 Publisher 对象 ID。命令仅授予当前同步范围需要的读取权限，不要使用 Client ID 替代对象 ID。</p>
        <SampleCodeBlock language={scriptLanguage} onLanguageChange={setScriptLanguage} sample={grantCommand}
          languageOptions={[
            { id: "powershell", label: "PowerShell" },
            { id: "bash", label: "Bash" },
            { id: "python", label: "Python" },
          ]}>
          <footer className="application-quickstart-footer">
            <span className="directory-script-tools">所需工具：{scriptTools.map(tool => <code key={tool} data-no-localize>{tool}</code>)}</span>
          </footer>
        </SampleCodeBlock>
      </details>
      <p>授权生效可能有延迟；验证失败时保留连接和输入，权限生效后再验证，不要重复创建身份。</p>
      <Button variant="outline" size="sm" className="directory-doc-button" nativeButton={false}
        render={<a href="https://learn.microsoft.com/entra/identity/managed-identities-azure-resources/assign-app-role-managed-identity-azure-cli" target="_blank" rel="noreferrer" />}>
        <MicrosoftLogo size={14} />Microsoft Graph 应用权限授权文档
      </Button>
    </> },
    { label: "部署配置", content: <>
      <p>在 API 和 Publisher 的部署配置中，将 <code className="directory-inline-code" data-no-localize>DIRECTORY_MANAGED_IDENTITY_TENANT_ID</code> 设为部署租户 ID。</p>
      <p>确认 <code className="directory-inline-code" data-no-localize>DIRECTORY_DEPLOYMENT_CLOUD</code> 与所选云一致，并启用 <code className="directory-inline-code" data-no-localize>DIRECTORY_SYNC_ENABLED</code>。</p>
      <p>托管身份仅支持部署所在租户和云；跨租户使用 Key Vault 应用凭据。</p>
      <dl className="runtime-diagnostic-facts">
        <div><dt>Tenant ID</dt><dd><code data-no-localize>{"<TENANT_ID>"}</code></dd></div>
        <div><dt>云环境</dt><dd><code data-no-localize>{cloud}</code></dd></div>
      </dl>
    </> },
    { label: "开始同步", content: <>
      <p>返回本页保存连接，验证后再启用。查看首次预览，审核后应用；审核应用前不会创建人员和部门。</p>
      <p>员工首次使用 Microsoft 登录时，按已验证的租户和对象身份自动关联人员；已登录员工在审核同步时自动关联。默认仅创建普通账号，菜单和数据范围遵循平台授权，模型权限另行配置；历史账号冲突需管理员审核。</p>
    </> },
  ]
  return <>
    <Button type="button" variant="outline" size="sm" disabled={disabled}
      onClick={() => { setStep(0); setOpen(true) }}>
      <CircleHelp size={14} />设置指引
    </Button>
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogContent className="registry-editor-dialog infrastructure-editor-dialog directory-setup-guide">
        <div className="registry-editor">
          <DialogHeader className="registry-editor-header"><DialogTitle>Entra ID 接入准备</DialogTitle>
            <DialogDescription>按章节查看设置说明，不代表 Azure 配置已完成。</DialogDescription></DialogHeader>
          <DialogClose render={<Button type="button" variant="ghost" size="icon-sm" className="registry-editor-close" />}>
            <X size={16} /><span className="sr-only">关闭</span>
          </DialogClose>
          <div className="registry-editor-body infrastructure-editor-body">
            <ol className="directory-setup-timeline" aria-label="设置章节">
              {steps.map((item, index) => <li key={item.label}>
                <button type="button" aria-current={step === index ? "page" : undefined} onClick={() => setStep(index)}>
                  <span className="directory-setup-node" aria-hidden="true">{index + 1}</span>
                  <span className="directory-setup-node-label">{item.label}</span>
                </button>
              </li>)}
            </ol>
            <section className="directory-setup-step" aria-label={steps[step].label}>
              <h3>{steps[step].label}</h3>
              {steps[step].content}
            </section>
          </div>
          <DialogFooter className="registry-editor-footer apim-onboarding-footer">
            <Button type="button" variant="ghost" disabled={step === 0} onClick={() => setStep(step - 1)}>
              <ChevronLeft size={14} />上一节
            </Button>
            <DialogClose render={<Button type="button" variant="outline" />}>关闭</DialogClose>
            {step < steps.length - 1
              ? <Button type="button" onClick={() => setStep(step + 1)}>下一节<ChevronRight size={14} /></Button>
              : <DialogClose render={<Button type="button" />}>返回填写</DialogClose>}
          </DialogFooter>
        </div>
      </DialogContent>
    </Dialog>
  </>
}

export function DirectoryConnectionFields({
  value, onChange, units, connection, nameLabel = "名称", autoFocus = false,
  collapseSyncOptions = false, disabled = false,
}: {
  value: DirectoryConnectionDraft
  onChange: (value: DirectoryConnectionDraft) => void
  units: DirectoryUnit[]
  connection?: DirectoryConnection
  nameLabel?: string
  autoFocus?: boolean
  collapseSyncOptions?: boolean
  disabled?: boolean
}) {
  const update = (patch: Partial<DirectoryConnectionDraft>) => onChange({ ...value, ...patch })
  const options = <>
    <Field><FieldLabel>同步范围</FieldLabel><DirectorySelect label="同步范围" value={value.scope}
      items={[{ value: "all_users", label: "全部人员" }, { value: "selected_groups", label: "指定组" }]}
      onChange={(scope) => update({ scope: scope as DirectoryConnectionDraft["scope"] })} /></Field>
    {value.scope === "all_users" && <Field><FieldLabel>部门来源</FieldLabel><DirectorySelect label="部门来源" value={value.default_department_id}
      items={[{ value: "entra", label: "Entra ID（自动创建部门）" }, ...units.filter((unit) => unit.kind === "department" && unit.status === "active").map((unit) => ({ value: unit.id, label: unit.name,
        display: <span data-no-localize title={unit.name}>{unit.name}</span> }))]}
      onChange={(default_department_id) => update({ default_department_id })} /></Field>}
    <Field><FieldLabel htmlFor="sync-interval">同步间隔（分钟）</FieldLabel><Input id="sync-interval" type="number"
      min={15} max={1440} required value={value.sync_interval_minutes}
      onChange={(event) => update({ sync_interval_minutes: Number(event.target.value) })} /></Field>
    <label className="directory-checkbox-line"><Checkbox checked={value.include_guests}
      onCheckedChange={(include_guests) => update({ include_guests })} />包含来宾</label>
  </>
  return <FieldSet disabled={disabled}>
    <FieldGroup>
      <Field><FieldLabel htmlFor="sync-name">{nameLabel}</FieldLabel><Input id="sync-name" autoFocus={autoFocus}
        required maxLength={160} value={value.name} onChange={(event) => update({ name: event.target.value })} /></Field>
      <Field><FieldLabel>云环境</FieldLabel><DirectorySelect label="云环境" value={value.cloud}
        items={[{ value: "public", label: "Azure" }, { value: "usgov", label: "Azure Government" }, { value: "china", label: "Azure China" }]}
        onChange={(cloud) => update({ cloud: cloud as DirectoryConnectionDraft["cloud"] })} /></Field>
      <Field><FieldLabel htmlFor="sync-tenant">Tenant ID</FieldLabel><Input id="sync-tenant" required value={value.tenant_id}
        maxLength={36} onChange={(event) => update({ tenant_id: event.target.value })} /></Field>
      <Field>
        <div className="registry-field-label-row"><FieldLabel>认证方式</FieldLabel>
          {value.authentication_mode === "managed_identity" &&
            <ManagedIdentitySetup cloud={value.cloud} scope={value.scope} disabled={disabled} />}
        </div>
        <DirectorySelect label="认证方式" value={value.authentication_mode}
          items={[{ value: "managed_identity", label: "托管身份" }, { value: "key_vault_secret", label: "Key Vault" }]}
          onChange={(authentication_mode) => update({ authentication_mode: authentication_mode as DirectoryConnectionDraft["authentication_mode"] })} />
      </Field>
      {value.authentication_mode === "key_vault_secret" && <>
        <Field><FieldLabel htmlFor="sync-client">Client ID</FieldLabel><Input id="sync-client" required maxLength={36}
          value={value.client_id} onChange={(event) => update({ client_id: event.target.value })} /></Field>
        <Field><FieldLabel htmlFor="sync-credential">Key Vault Secret URI</FieldLabel><Input id="sync-credential" type="url"
          required={!connection?.credential_configured} maxLength={512} value={value.credential_ref}
          onChange={(event) => update({ credential_ref: event.target.value })} /></Field>
      </>}
      <p className="directory-source-help">{value.scope === "all_users"
        ? value.default_department_id === "entra"
          ? "同步所选租户的全部人员，按 Entra ID 的部门信息自动建立部门，无需预建部门或组映射。"
          : "同步所选租户的全部人员，统一放入所选本地部门。"
        : "仅同步指定组的成员；需先建立目标部门或团队并保存组映射。"}</p>
      {value.scope === "all_users" && value.default_department_id === "entra" &&
        <p className="directory-source-help">Entra ID 未填写部门的人员保留为未分配；不会从组关系推断团队层级。</p>}
      {collapseSyncOptions
        ? <details className="directory-source-options"><summary>同步选项</summary><FieldGroup>{options}</FieldGroup></details>
        : options}
    </FieldGroup>
  </FieldSet>
}

function ConnectionEditor({ organization, units, connection, capabilities, onClose, onSaved }: {
  organization: DirectoryOrganization; units: DirectoryUnit[]; connection?: DirectoryConnection
  capabilities: DirectoryCapabilities; onClose: () => void; onSaved: () => Promise<void>
}) {
  const [draft, setDraft] = useState(() => directoryConnectionDraft(capabilities, connection))
  const [dirty, setDirty] = useState(false)
  const { confirmLeave, leaveDialog } = useDirectoryLeaveGuard(dirty)
  const key = useMemo(() => crypto.randomUUID(), [])
  const save = useMutation({
    mutationFn: () => {
      const value = directoryConnectionWrite(organization.id, draft, connection)
      return connection ? directoryApi.updateConnection(connection.id, value) : directoryApi.createConnection(value, key)
    },
    onSuccess: async () => { setDirty(false); await onSaved(); onClose() },
  })
  const close = () => {
    if (!save.isPending) confirmLeave(onClose)
  }
  const submit = (event: FormEvent) => { event.preventDefault(); save.mutate() }
  return <Dialog open onOpenChange={(open) => { if (!open) close() }}>
    <DialogContent className="directory-dialog">
      <DialogHeader><DialogTitle>{connection ? "编辑目录连接" : "新增目录连接"}</DialogTitle>
        <DialogDescription data-no-localize>{organization.name}</DialogDescription></DialogHeader>
      <form onSubmit={submit} onChange={() => setDirty(true)}>
        <DirectoryConnectionFields value={draft} onChange={(value) => { setDraft(value); setDirty(true) }}
          units={units} connection={connection} autoFocus disabled={save.isPending} />
        {save.error && <Alert><AlertDescription>{save.error.message}</AlertDescription></Alert>}
        <DialogFooter><Button type="button" variant="outline" disabled={save.isPending} onClick={close}>取消</Button>
          <Button type="submit" disabled={save.isPending}>
            <Save data-icon="inline-start" />保存</Button></DialogFooter>
      </form>
    </DialogContent>
    {leaveDialog}
  </Dialog>
}

function MappingEditor({ connection, mappings, units, onSaved }: {
  connection: DirectoryConnection; mappings: DirectoryGroupMapping[]; units: DirectoryUnit[]
  onSaved: () => Promise<void>
}) {
  const [items, setItems] = useState(mappings)
  const [dirty, setDirty] = useState(false)
  const { leaveDialog } = useDirectoryLeaveGuard(dirty)
  const save = useMutation({
    mutationFn: () => directoryApi.setMappings(connection.id, items, connection.revision),
    onSuccess: async () => { setDirty(false); await onSaved() },
  })
  const update = (index: number, patch: Partial<DirectoryGroupMapping>) => {
    setItems((values) => values.map((item, itemIndex) => itemIndex === index ? { ...item, ...patch } : item))
    setDirty(true)
  }
  return <section className="directory-sync-section directory-sync-mappings">
    {leaveDialog}
    <header className="directory-sync-head"><h3>组映射</h3><Button variant="outline" size="sm" onClick={() => {
      setItems((values) => [...values, { group_id: "", unit_id: "", membership_mode: "direct", enabled: true }]); setDirty(true)
    }}><Plus data-icon="inline-start" />新增映射</Button></header>
    <FieldGroup className="directory-mapping-list">{items.map((item, index) => <div key={index} className="directory-mapping-row">
      <Field><FieldLabel htmlFor={`sync-group-${index}`}>组 ID</FieldLabel>
        <Input id={`sync-group-${index}`} value={item.group_id} maxLength={36}
          onChange={(event) => update(index, { group_id: event.target.value })} /></Field>
      <Field><FieldLabel>目标部门或团队</FieldLabel><DirectorySelect label="目标部门或团队" value={item.unit_id}
        items={units.filter((unit) => unit.status === "active").map((unit) => ({
          value: unit.id, label: `${unit.kind === "department" ? "部门" : "团队"} · ${unit.name}`,
          display: <>{unit.kind === "department" ? "部门" : "团队"} · <span data-no-localize title={unit.name}>{unit.name}</span></>,
        }))} onChange={(unit_id) => update(index, { unit_id })} /></Field>
      <Field><FieldLabel>成员范围</FieldLabel><DirectorySelect label="成员范围" value={item.membership_mode}
        items={[{ value: "direct", label: "直接成员" }, { value: "transitive", label: "递归成员" }]}
        onChange={(membership_mode) => update(index, { membership_mode: membership_mode as "direct" | "transitive" })} /></Field>
      <label className="directory-checkbox-line directory-mapping-enabled"><Checkbox checked={item.enabled}
        onCheckedChange={(enabled) => update(index, { enabled })} /><span>启用</span></label>
      <Button variant="ghost" size="icon-sm" aria-label="移除映射" title="移除映射" onClick={() => {
        setItems((values) => values.filter((_, itemIndex) => itemIndex !== index)); setDirty(true)
      }}><Trash2 /></Button>
    </div>)}</FieldGroup>
    {!items.length && <Empty><EmptyTitle>暂无映射</EmptyTitle></Empty>}
    {save.error && <Alert><AlertDescription>{save.error.message}</AlertDescription></Alert>}
    <div className="directory-sync-footer"><Button size="sm" disabled={!dirty || save.isPending || items.some((item) => !item.group_id || !item.unit_id)}
      onClick={() => save.mutate()}><Save data-icon="inline-start" />保存映射</Button></div>
  </section>
}

function BindingDialog({ connection, job, change, onSaved, onClose }: {
  connection: DirectoryConnection; job: DirectorySyncJob; change: DirectorySyncChange
  onSaved: () => Promise<void>; onClose: () => void
}) {
  const [query, setQuery] = useState(change.payload.profile?.mail ?? "")
  const [personId, setPersonId] = useState("")
  const [login, setLogin] = useState(false)
  const people = useQuery({
    queryKey: ["directory", "binding-candidates", connection.organization_id, query],
    queryFn: () => directoryApi.people({ organization_id: connection.organization_id, query }),
  })
  const person = people.data?.items.find((item) => item.id === personId)
  const save = useMutation({
    mutationFn: () => directoryApi.bindExternalPerson(connection.id, change.object_id, {
      person_id: personId, job_id: job.id, expected_revision: person?.revision, bind_login_identity: login,
    }),
    onSuccess: async () => { await onSaved(); onClose() },
  })
  return <Dialog open onOpenChange={(open) => { if (!open && !save.isPending) onClose() }}>
    <DialogContent className="directory-dialog"><DialogHeader><DialogTitle>关联来源人员</DialogTitle>
      <DialogDescription data-no-localize>{change.payload.profile?.displayName ?? change.object_id}</DialogDescription></DialogHeader>
      <FieldGroup>
        <p>跨人员改绑前，请先在“人员状态”归档原人员，再选择登录账号已关联的人员。账号、预算和主计费部门不会转移。</p>
        <Field><FieldLabel htmlFor="sync-person-search">搜索人员</FieldLabel><Input id="sync-person-search" value={query}
          maxLength={200} onChange={(event) => { setQuery(event.target.value); setPersonId(""); setLogin(false) }} /></Field>
        <Field><FieldLabel>本地人员</FieldLabel><DirectorySelect label="本地人员" value={personId}
          items={(people.data?.items ?? []).map((item) => ({ value: item.id, label: `${item.display_name} · ${item.governance_user_id}`,
            display: <span data-no-localize title={item.display_name}>{item.display_name} · {item.governance_user_id}</span> }))}
          onChange={(id) => { setPersonId(id); setLogin(false) }} /></Field>
        <label className="directory-checkbox-line"><Checkbox checked={login} disabled={!person?.app_user_id}
          onCheckedChange={setLogin} />同时授权此 Entra 身份登录已关联账号</label>
        {login && <p>已有未关联、仅持有此身份的成员登录账号将被停用，其会话将失效；人员原有账号和计费标识保持不变。</p>}
      </FieldGroup>
      {(save.error || people.error) && <Alert><AlertDescription>{(save.error || people.error)?.message}</AlertDescription></Alert>}
      <DialogFooter><Button variant="outline" disabled={save.isPending} onClick={onClose}>取消</Button>
        <Button disabled={!person || save.isPending} onClick={() => save.mutate()}><Link2 data-icon="inline-start" />确认关联</Button></DialogFooter>
    </DialogContent>
  </Dialog>
}

function SyncReview({ connection, job, capabilities, units, onSaved }: {
  connection: DirectoryConnection; job: DirectorySyncJob; capabilities: DirectoryCapabilities
  units: DirectoryUnit[]
  onSaved: () => Promise<void>
}) {
  const [offset, setOffset] = useState(0)
  const [approveMissing, setApproveMissing] = useState(false)
  const [approveMass, setApproveMass] = useState(false)
  const [binding, setBinding] = useState<DirectorySyncChange | null>(null)
  const changes = useQuery({
    queryKey: ["directory", "sync-changes", job.id, job.status, offset],
    queryFn: () => directoryApi.syncChanges(job.id, offset),
  })
  const mutate = useMutation({
    mutationFn: (action: "apply" | "cancel") => action === "apply"
      ? directoryApi.applySync(job.id, capabilities.directory_version, approveMissing, approveMass)
      : directoryApi.cancelSync(job.id),
    onSuccess: onSaved,
  })
  const canApply = job.status === "awaiting_review"
    && !(job.summary.blocking_conflicts ?? job.summary.conflicts)
    && (!job.summary.missing || approveMissing) && (!job.summary.mass_change || approveMass)
  return <section className="directory-sync-section directory-sync-review">
    <header className="directory-sync-head"><h3>同步差异</h3><Badge>{jobNames[job.status]}</Badge></header>
    <div className="directory-sync-summary">
      {(["create", "update", "conflicts", "ignored", "missing"] as const).map((key) =>
        <span key={key}><small>{decisionNames[key === "conflicts" ? "conflict" : key]}</small><strong>{job.summary[key] ?? 0}</strong></span>)}
    </div>
    {Boolean(job.summary.deferred_conflicts) && <Alert><AlertDescription>
      主计费部门冲突将保留，不修改现有归属或预算；其他已审核差异及来源停用仍可应用。
    </AlertDescription></Alert>}
    {Boolean(job.summary.skipped_conflicts) && <Alert><AlertDescription>
      身份冲突条目将跳过；本连接已绑定条目仍会更新来源停用状态，其他已审核变更仍可应用。跳过不代表身份冲突已解决。
    </AlertDescription></Alert>}
    {job.error_code && <Alert><AlertDescription>
      {job.error_code === "managed_identity_unavailable"
        ? "同步身份不可用。请按托管身份设置步骤启用 API 和 Publisher 的系统分配身份，再重新预览。"
        : job.error_code === "graph_permission_denied"
          ? "Graph 读取权限不足。请按设置步骤为 API 和 Publisher 授权，权限生效后再重新预览。"
          : job.error_code}
    </AlertDescription></Alert>}
    {(changes.error || mutate.error) && <Alert><AlertDescription>{(changes.error || mutate.error)?.message}</AlertDescription></Alert>}
    <div className="directory-table-scroll" aria-busy={changes.isPending}>
    {changes.isPending && <span className="sr-only" role="status">正在加载</span>}
    <ResizableTable className="directory-table directory-sync-table" minWidths={syncColumnMinWidths} resizeAtAllWidths>
      <thead><tr><th><span title="人员">人员</span></th><th><span title="变更">变更</span></th><th><span title="目标部门">目标部门</span></th><th><span title="结果">结果</span></th></tr></thead>
      <tbody>{changes.isPending ? <DirectorySkeletonRows columns={syncColumnMinWidths.length} /> : (changes.data?.items ?? []).map((change) => <tr key={change.object_id}>
        <td data-no-localize>{change.payload.profile?.displayName ?? change.payload.person_id ?? change.object_id}
          <small>{change.payload.profile?.mail ?? change.payload.profile?.userPrincipalName ?? change.object_id}</small></td>
        <td>{decisionNames[change.decision] ?? change.decision}</td>
        <td data-no-localize>{change.payload.department_name ?? units.find((unit) => unit.id === change.payload.department_id)?.name ?? change.payload.department_id ?? "--"}</td>
        <td>{change.conflict_code ? conflictNames[change.conflict_code] ?? change.conflict_code : "--"}
          {["explicit_person_binding_required", "login_identity_conflict"].includes(change.conflict_code ?? "") && job.status === "awaiting_review" &&
            <Button size="sm" variant="outline" onClick={() => setBinding(change)}><Link2 data-icon="inline-start" />关联人员</Button>}</td>
      </tr>)}</tbody>
    </ResizableTable></div>
    {changes.data?.total === 0 && <Empty><EmptyTitle>暂无差异</EmptyTitle></Empty>}
    <div className="directory-pagination">
      <Button size="icon-sm" variant="outline" aria-label="上一页" title="上一页" disabled={!offset}
        onClick={() => setOffset((value) => Math.max(0, value - 50))}><ChevronLeft /></Button>
      <Button size="icon-sm" variant="outline" aria-label="下一页" title="下一页" disabled={offset + 50 >= (changes.data?.total ?? 0)}
        onClick={() => setOffset((value) => value + 50)}><ChevronRight /></Button>
    </div>
    {job.status === "awaiting_review" && <FieldGroup className="directory-sync-approvals">
      {Boolean(job.summary.missing) && <label className="directory-checkbox-line">
        <Checkbox checked={approveMissing} onCheckedChange={setApproveMissing} /><span>批准来源缺失人员停用</span></label>}
      {job.summary.mass_change && <label className="directory-checkbox-line">
        <Checkbox checked={approveMass} onCheckedChange={setApproveMass} /><span>批准超过 20% 的来源成员减少</span></label>}
    </FieldGroup>}
    <div className="directory-sync-actions directory-sync-footer">
      {job.status === "awaiting_review" && <Button size="sm" disabled={!canApply || mutate.isPending} onClick={() => mutate.mutate("apply")}>
        <Check data-icon="inline-start" />应用已审核差异</Button>}
      {["queued", "running", "awaiting_review", "conflicted"].includes(job.status) &&
        <Button variant="outline" size="sm" disabled={mutate.isPending} onClick={() => mutate.mutate("cancel")}><X data-icon="inline-start" />取消任务</Button>}
    </div>
    {binding && <BindingDialog connection={connection} job={job} change={binding} onSaved={onSaved} onClose={() => setBinding(null)} />}
  </section>
}

export function DirectorySyncPanel({ organization, units, capabilities, onSaved }: {
  organization: DirectoryOrganization; units: DirectoryUnit[]; capabilities: DirectoryCapabilities
  onSaved: () => Promise<void>
}) {
  const { user } = useAuth()
  const [selected, setSelected] = useState("")
  const [jobId, setJobId] = useState("")
  const [editor, setEditor] = useState<DirectoryConnection | "new" | null>(null)
  const [mappingReset, setMappingReset] = useState(0)
  const guardConfiguration = (action: () => void) => confirmDirectoryLeave(() => {
    setMappingReset((value) => value + 1)
    action()
  })
  const connections = useQuery({
    queryKey: ["directory", "connections", user?.id, user?.directory_scope_key ?? "global"], queryFn: directoryApi.connections,
  })
  const available = (connections.data ?? []).filter((item) => item.organization_id === organization.id)
  const connection = available.find((item) => item.id === selected) ?? available[0]
  const mappings = useQuery({
    queryKey: ["directory", "mappings", connection?.id, connection?.revision],
    queryFn: () => directoryApi.mappings(connection!.id), enabled: Boolean(connection),
  })
  const jobs = useQuery({
    queryKey: ["directory", "sync-jobs", connection?.id],
    queryFn: () => directoryApi.syncJobs(connection!.id), enabled: Boolean(connection),
    refetchInterval: (query) => query.state.data?.some((job) => ["queued", "running", "applying"].includes(job.status)) ? 3000 : false,
  })
  const job = jobs.data?.find((item) => item.id === jobId) ?? jobs.data?.[0]
  const run = useMutation({
    mutationFn: async (action: "validate" | "toggle" | "full" | "delta"): Promise<unknown> => {
      if (!connection) throw new Error("请选择目录连接。")
      if (action === "validate") return directoryApi.validateConnection(connection.id)
      if (action === "toggle") return directoryApi.updateConnection(connection.id, {
        ...connectionValue(connection), enabled: !connection.enabled,
      })
      return directoryApi.sync(connection.id, action, crypto.randomUUID())
    },
    onSuccess: async () => { await onSaved(); await jobs.refetch() },
  })
  useEffect(() => { setJobId("") }, [connection?.id])
  const error = connections.error || mappings.error || jobs.error || run.error
  return <div className="directory-sync">
    <div className="directory-toolbar">
      <DirectorySelect label="目录连接" value={connection?.id ?? ""} items={available.map((item) => ({ value: item.id, label: item.name,
        display: <span data-no-localize title={item.name}>{item.name}</span> }))}
        onChange={(value) => confirmDirectoryLeave(() => setSelected(value))} />
      <Button variant="outline" size="sm" onClick={() => guardConfiguration(() => setEditor("new"))}><Plus data-icon="inline-start" />新增目录连接</Button>
    </div>
    {error && <Alert><AlertDescription>{error.message}</AlertDescription></Alert>}
    {connections.isPending ? <DirectoryListSkeleton /> : !connection ? <Empty><EmptyTitle>暂无目录连接</EmptyTitle></Empty> : <>
      <section className="directory-sync-section directory-sync-connection">
        <header className="directory-sync-head"><h3 data-no-localize title={connection.name}>{connection.name}</h3><div>
          <Badge variant="outline">{connection.enabled ? "启用" : "停用"}</Badge>
          <Badge variant="outline">{connection.validated_revision === connection.revision ? "已验证" : "未验证"}</Badge>
        </div></header>
        <dl className="directory-sync-details">
          <div><dt>Tenant ID</dt><dd><code data-no-localize>{connection.tenant_id}</code></dd></div>
          <div><dt>认证方式</dt><dd><span data-no-localize>{({ public: "Azure", usgov: "Azure Government", china: "Azure China" })[connection.cloud]}</span>
            <span>{connection.authentication_mode === "managed_identity" ? "托管身份" : "Key Vault"}</span></dd></div>
          <div><dt>同步范围</dt><dd>{connection.scope === "all_users" ? "全部人员" : "指定组"}</dd></div>
          {connection.scope === "all_users" && <div><dt>部门来源</dt><dd>
            {connection.default_department_id === null
              ? "Entra ID（自动创建部门）"
              : <span data-no-localize>{units.find((unit) => unit.id === connection.default_department_id)?.name ?? connection.default_department_id}</span>}
          </dd></div>}
        </dl>
        {connection.authentication_mode === "managed_identity" &&
          <ManagedIdentitySetup cloud={connection.cloud} scope={connection.scope} disabled={run.isPending} />}
        {capabilities.sync_available === false && <Alert><AlertDescription>
          目录同步工作进程未启用。请部署管理员在 API 和 Publisher 中启用 <code className="directory-inline-code" data-no-localize>DIRECTORY_SYNC_ENABLED</code>，再返回验证。
        </AlertDescription></Alert>}
        <p className="directory-source-help">{connection.scope === "selected_groups"
          ? "先保存组映射，再验证连接并启用。启用后先查看已有同步任务，审核预览后应用。"
          : connection.default_department_id === null
            ? "无需预建部门或映射。验证连接并启用后，先查看已有同步任务；预览中的人员和部门只有审核应用后才会入库。"
            : "验证连接并启用后，人员将进入已配置的本地部门；先查看已有同步任务，审核预览后应用。"}</p>
        <p className="directory-source-help">同步人员资料不会自动创建登录账号或授予模型权限；账号关联和访问授权需另行配置。</p>
      <div className="directory-sync-actions directory-sync-footer">
        <Button variant="outline" size="sm" onClick={() => guardConfiguration(() => setEditor(connection))}><Pencil data-icon="inline-start" />编辑</Button>
        <Button variant="outline" size="sm" disabled={run.isPending} onClick={() => guardConfiguration(() => run.mutate("validate"))}><ShieldCheck data-icon="inline-start" />验证连接</Button>
        <Button variant="outline" size="sm" disabled={run.isPending || (!connection.enabled && connection.validated_revision !== connection.revision)}
          onClick={() => guardConfiguration(() => run.mutate("toggle"))}><Check data-icon="inline-start" />{connection.enabled ? "停用连接" : "启用连接"}</Button>
        <Button size="sm" disabled={run.isPending || !connection.enabled || !capabilities.sync_available}
          onClick={() => guardConfiguration(() => run.mutate("full"))}><RefreshCw data-icon="inline-start" />全量预览</Button>
        <Button variant="outline" size="sm" disabled={run.isPending || !connection.enabled || !capabilities.sync_available}
          onClick={() => guardConfiguration(() => run.mutate("delta"))}><RefreshCw data-icon="inline-start" />增量预览</Button>
      </div>
      </section>
      {connection.scope === "selected_groups" && (mappings.isPending
        ? <section className="directory-sync-section directory-sync-mappings">
          <header className="directory-sync-head"><h3>组映射</h3></header><DirectoryListSkeleton />
        </section>
        : mappings.data && <MappingEditor
          key={`${connection.id}:${connection.revision}:${mappingReset}`} connection={connection} mappings={mappings.data} units={units} onSaved={onSaved} />)}
      <section className="directory-sync-section directory-sync-job-panel"><header className="directory-sync-head"><h3>同步任务</h3>
        <Button variant="ghost" size="icon-sm" aria-label="刷新同步任务" title="刷新同步任务" onClick={() => void jobs.refetch()}><RefreshCw /></Button></header>
        <div className="directory-sync-jobs" aria-busy={jobs.isPending}>{jobs.isPending ? <DirectoryListSkeleton /> : (jobs.data ?? []).map((item) => <button type="button" key={item.id} className="directory-job-row"
          aria-pressed={job?.id === item.id} onClick={() => setJobId(item.id)}>
          <span>{item.mode === "full" ? "全量" : "增量"}</span><Badge>{jobNames[item.status]}</Badge>
          <time data-no-localize>{new Date(item.created_at).toLocaleString()}</time>
        </button>)}</div>
        {jobs.data?.length === 0 && <Empty><EmptyTitle>暂无同步任务</EmptyTitle></Empty>}
      </section>
      {job && <SyncReview key={job.id} connection={connection} job={job} capabilities={capabilities} units={units}
        onSaved={async () => { await onSaved(); await jobs.refetch() }} />}
    </>}
    {editor && <ConnectionEditor organization={organization} units={units} capabilities={capabilities}
      connection={editor === "new" ? undefined : editor} onClose={() => setEditor(null)} onSaved={onSaved} />}
  </div>
}
