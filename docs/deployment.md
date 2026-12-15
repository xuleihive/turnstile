# Deployment

## Scope

Turnstile infrastructure includes PostgreSQL, Event Hubs, Storage, Key Vault, Application Insights, the Web App, telemetry and control-plane Functions, and APIM configuration. FastAPI and the observer each have a dedicated App Service Plan. The telemetry and control-plane Functions each have a separate Flex Consumption plan, deployment container, and VNet subnet. An Azure Monitor alert emails `bootstrapOwnerEmail` when every budget ledger sync in 30 minutes failed. The templates do not create Azure AI Foundry projects or provider model deployments.

The API, telemetry and control-plane Functions, observer, and budget ledger require public service endpoints for package deployment or runtime traffic. They explicitly enable public network access and carry the resource-level `SecurityControl=Ignore` tag so an organization-level network Modify policy does not silently disable them. The exemption is not applied at resource-group scope; platform Storage and Key Vault resources designed for private-link access remain private.

## Directory and user gateway compatibility

### Compatible Runtime Updates

Keep the existing private deployment state, directory authority and matched API, Control-plane
and Telemetry packages. Existing installations must use a reviewed directory upgrade to change
from `legacy` to `database`; fresh directory initialization is never a runtime-update shortcut.
Apply new numbered migrations without editing applied checksums or resetting usage and budgets.
Migration `053_preserve_legacy_manual_prices` records existing unconfigured prices as manual,
`054_password_client_revocation` revokes desktop authorizations on password changes and resets,
and `055_user_gateway_retirement` retains cleanup work until native subscriptions are retired.
`056_client_jwt_only` adds immutable credential contracts, a monotonic installation
compatibility floor and keyless grant bindings;
it does not deploy or enable an API, change budgets, or rewrite historical usage.
`057_client_jwt_preparation` schedules unactivated JWT-only candidates without
publishing user grants, then keeps a ready candidate until activation or expiration.

For JWT-only rollout, deploy compatible code with the opt-in disabled, validate native
Keychain lifecycle and the independent managed APIM ingress in an approved test environment,
and then enable the explicit flag for the approved rollout. Prevalidate the new entry before
reauthorizing installations. The plugin prepares and verifies the new ingress before
catalog activation; preparation failure leaves the old grant active. Grant activation
is the atomic authorization cutover; do not
wait for later inference acceptance to revoke the old grant. Keep the old/new grant mapping,
retire only the old grant's consumer subscription and keys, and confirm scoped local cleanup.
Other installations, original application subscriptions and ordinary key clients stay intact.

The rollback floor is a tested version that supports JWT-only, the new credential contract
and secure storage. Retired grants and keys cannot be restored by software rollback. Pause
the rollout and repair or reauthorize if acceptance fails; do not disable authentication.

Legacy installations retain their existing member analysis, budget, invocation, Router,
load-balancing, release-history and subscription read pages, plus the unassigned-user
cost-center request form. Model-availability management reads remain Owner-only in legacy mode.
Database-directory installations continue to use their configured menu grants and row scopes.
Budget navigation may read its scoped directory without the organization-management menu; it
does not acquire directory mutation, connection or audit permissions.

Direct user credentials require an active, verified fixed program. Downloading a ZIP does not
provision a native subscription. The first credential binding queues existing Publisher work;
that worker performs the program refresh before staging and activating its subscription.
Revocation and expiration delete only the grant-owned native subscription.
Cleanup continues when direct authorization is disabled. Authentication already installed
in the fixed program is retained so disabling a feature cannot prevent future program updates.
Before enabling direct user credentials on an existing target, separately review and apply the
target-scoped Publisher role with `userGatewayRetirementEnabled=true` in
`infra/modules/control-plane-apim-rbac.bicep`. It adds only
`Microsoft.ApiManagement/service/subscriptions/delete` to the existing APIM-scoped role, without
granting service, API or Gateway deletion. Keep this permission until pending retirements finish;
an application feature flag does not authorize or perform an Azure role change.
This module replaces the shared custom-role definition rather than appending one action.
Reuse the target's existing APIM, Publisher identity and probe-subscription parameters, and
explicitly preserve `databricksOAuthEnabled=true` if Databricks OAuth is enabled. Its default
`false` would remove the six existing `authorizationProviders/*` actions. Review the complete
role diff before applying; do not update this shared role with only the retirement flag.

JWT-only ingress preparation also requires `userGatewayJwtOnlyEnabled=true` in the
Publisher RBAC module (or the matching root-template parameter). This explicit,
default-off permission adds only
`Microsoft.ApiManagement/service/apis/operations/write` for creating the separate API's
operations; ordinary model publications retain their existing permissions. Apply the
reviewed role update before enabling `CLIENT_GATEWAY_JWT_ONLY_ENABLED`, preserving the
OAuth and retirement flags required by that target. The runtime flag does not update RBAC.
All grants preparing the same native APIM/API share a database transaction advisory lock
from initial ingress inspection through activation readback. A busy target is deferred.
Because the lock alone cannot fence an ARM request already in flight when its database
connection is lost, each verified source program and signing-key set maps to a separate,
content-addressed immutable API (`turnstile-users-<24hex>`). All writers for the same
fingerprint upload identical final policy and operation bytes, rechecking the lock before
each write and after readback, so a late in-flight PUT cannot drift a successor's live
program. Program or signing-key changes produce a new fingerprinted API without mutating
previous ones.

Retries verify a matching active API and all of its policies without writing to it. An
owned API left with the exact known `503 Preparing` policy is recovered back to its
deterministic executable policies; unexpected policy or contract changes still fail
closed. This flow does not grant API deletion or modify the original key-authenticated
API.

Activation is **forward-only relative to v1.5.4**: its strict fixed-program reader cannot parse
the persisted `personal_router_enabled` capability. Do not roll back only application packages
after activation. A return to older software requires a separately reviewed, drained compatibility
transition; switching the feature flag off does not provide that transition.

Fresh fixed-program policies must remain below 480 KiB, retaining at least 32 KiB below APIM's
512 KiB document limit.

`platform-network.bicep` owns the complete platform subnet collection for new and existing APIM
installation shapes. Standard v2 retains `snet-apim-outbound`; Developer retains
`snet-apim-injection`. Before deploying a network change, review an authorized Azure what-if,
especially for partially installed or hotfixed networks. Never remove an in-use or customer-added
subnet to make a template match.

## Prepare for v1.4

Turnstile v1.4 is the current public release. Upgrading an existing installation requires
reviewing the migrations and protocol steps below in addition to uploading application packages.
The table lists the changes introduced in v1.2; an installation already on v1.2 has them. v1.3 adds
migration `029_model_intelligent_router`, and installations created by an earlier release must
[enable Decision and image generation](#enable-decision-and-image-generation) before publishing
those models. v1.4 adds no migration and no Bicep change. After its packages are deployed, the
Control-plane refreshes the gateway program installed by the deployer to the v1.4 parent policy
(`infra/policies/foundry-finops-policy.xml`) and operation policies, including the backend-pool
retry, the 403 denial body, and Responses cache-write usage.

> [!WARNING]
> The complete previous-formal-release-to-v1.4 upgrade journey remains unverified. Fresh-install
> and retained-target candidate update checks do not replace that evidence. Native Router SSE
> buffering and long mobile budget-preview overlap remain known limitations; review the
> [v1.4 release notes](https://github.com/xuleihive/turnstile/releases/tag/v1.4) before upgrading.

After the Control-plane refresh, verify Responses JSON/SSE usage, the original admission-price
snapshot, and exactly-once settlement rather than relying on HTTP 200 or telemetry display alone.
The fix does not rewrite earlier overcharges, failed settlement tasks, or pending reservations;
historical remediation requires separate authorization and retained evidence.

| Change | Required preparation | Verify before use |
| --- | --- | --- |
| Catalog pricing, discounts and context tiers | Compatible API, Control Plane and Telemetry readers; migrations through 009 | Regional references, all price buckets, explicit tier boundaries and preserved historical snapshots. |
| Registered targets, initialization and multi-target API publication | Migrations 011-013 and target-specific worker configuration | Exact APIM identity, endpoint trust, declared capabilities and per-target results; multi-target publication is an API workflow, not a multi-select Add Model form. |
| Create a Self-hosted Gateway | Migration 014 and the separately reviewed Gateway-management permissions | API association, a running operator-managed container, HTTPS, restart-persistent ingress and configuration-token renewal. |
| Platform invocation attempts and explicit Gateway selection | Migration 015 and compatible API readers | Failures remain visible; selected Gateway scope is respected; incomplete usage is not billed as zero. |
| Versioned model availability | Migration 016, compatible workers, Table access, all retained Revision policies and self-hosted enrollment | Full fresh coverage, disabled rejection and enabled recovery across all serving Gateways. |
| Atomic budget execution | Separate opt-in flags, identities and reviewed cutover | Existing balances, admission, completion and recovery; an application update does not activate the protocol. |

1. Back up the existing private deployment state in an approved secret store. Keep the database,
  APIM/API identities, model references, budgets and historical releases; do not start with a new
  deployment state to upgrade an existing installation.
2. Select and validate one compatible application candidate. Inspect which numbered migrations are
  missing and retain the checksums of all applied migrations. Never edit an applied migration.
3. Review separate infrastructure and policy changes, permissions, network reachability and the
  expected maintenance impact. Do not grant APIM operation-creation rights to the runtime Publisher.
4. Deploy the matching application packages and approved migrations, then verify the actual mounted
  packages, served frontend assets, Function host/index and API contracts.
5. Complete each enabled feature's own installation and real acceptance checks. Record missing
  prerequisites as unavailable, and preserve prior failures and in-flight request evidence.

Follow the [availability installation](#model-availability-installation),
[Self-hosted Gateway management](#self-hosted-gateway-management) and
[budget cutover](#budget-execution-cutover) sections only for the capabilities being installed.
There is no single package-only command that proves all of these protocols ready.

## Model availability installation

Availability is an application and Gateway protocol upgrade. Deploying the UI alone does not
install admission protection. The public base infrastructure does not automatically reconcile
existing Revision policies or self-hosted rejoin controls. The runtime Publisher remains unable
to create APIM operations; its existing `ensure_operation` path only verifies installed operations.
The independent [installation tool](../scripts/install_model_availability.py) is an operator tool,
not a background Publisher permission expansion.

Before installation, authorize the exact database, APIM service/API, every retained Revision and
the shared primary Table. Preserve migration checksums, model/price/default/access/budget data,
policy ETags and hashes. Quiesce publication and administrative writers and arrange a reviewed
maintenance window: the installer updates policies in place and stops at the first uncertain or
mismatched result; it is not a zero-downtime or automatic rollback workflow. Ensure compatible
API and Control Plane packages, migration `016_model_availability`, exact scoped identities,
network reachability and Table access are available before admitting normal traffic.

An installation manifest validates against `AvailabilityInstallation`. It contains explicit
`subscription_id`, `resource_group`, `service_name`, `target_id`, `api_id`, `table_endpoint`,
`table_name` and `revisions`. Each revision entry is a `ModelAvailabilityPolicyAdoption` with a
unique adoption ID, target/API/Revision, exact alias-to-model-UUID mapping, alias-to-native-Gateway
scope, and SHA-256 values for `parent` and every original operation policy. Do not infer model
identity from a name alone or omit historical revisions. Keep manifests and journals outside Git;
they contain environment identity but must contain no credentials.

```bash
uv run python -m scripts.install_model_availability <installation-manifest.json>
uv run python -m scripts.install_model_availability <installation-manifest.json> \
  --expected-plan-sha256 <reviewed-plan-sha256> --journal <new-installation-journal.jsonl>
```

The first command is read-only and reports exact paths and baseline/candidate digests. Review
that plan before the second command. Every existing policy write uses its concrete `If-Match`
ETag; new diagnostic operations use `If-None-Match`. The journal is created exclusively with
mode `0600` and records intent before each write. A lost response or bad readback leaves the
attempt unresolved and prevents replay using that journal. Do not delete the journal or rerun
under a new name to bypass that stop. Inspect exact ARM state and derive a separately reviewed
recovery plan. The operator needs installation rights for the selected API operations; do not
grant those rights to the ordinary Publisher.

For self-hosted Gateways, separately verify the controller's complete instance inventory and
fenced installation/rejoin behavior. Record a `ModelAvailabilityNodeEnrollment` for every
deployment, including retained retired deployments: exact direct HTTPS node endpoints, instance
IDs, revisioned controller evidence, fenced-installation evidence and the
`enrolled_nodes_only_guarded_bootstrap` contract. `save_model_availability_node_enrollment`
requires the matching target inventory digest, next enrollment revision and actor. This port does
not provide a generic controller, VM reconciler or an enrollment HTTP endpoint. Do not invent
evidence hashes or mark enrollment complete from a load-balanced endpoint probe. Old unguarded
nodes must not be able to rejoin and receive consumer traffic.

After policy installation, the normal Control Plane projects retained model identities and
verifies full coverage. Keep traffic gated until the database and Table revisions, all catalogs,
all managed/self-hosted HEAD surfaces and node leases agree. The UI must remain unverified when
any requirement is absent. Validate disabled admission, enabled recovery, stale/conflicting
commands, worker lease loss and unchanged financial history on the explicitly approved targets.
Local tests do not establish Azure policy acceptance, PostgreSQL concurrency or actual node fencing.

## Self-hosted Gateway management

The optional [access template](../infra/self-hosted-gateway-access.bicep) enables Turnstile to
manage new Self-hosted Gateway configurations on an **existing** APIM service. It never creates
an APIM instance, server, network or container and is not invoked by the default installation.
Use explicit subscription, APIM resource group/name, API managed-identity principal ID and
Control-plane principal ID. Review a subscription-level what-if before applying it; only the two
new role definitions and two assignments scoped to that exact APIM service are expected.

The Worker role allows Gateway creation, API association and necessary inventory/permission reads.
The API role allows Gateway and association reads plus `gateways/generateToken/action` only.
Neither role grants Gateway deletion, model subscription key reads, shared-key rotation, policy
updates or role assignment. The existing Publisher role is unchanged. These installation-time
permissions require operator authorization; the application never grants itself additional roles.

Before rollout, approve and apply only migration `014_self_hosted_gateway_provisioning`, preserving
existing migration checksums and history. Deploy matching API, Control-plane and shared-model
readers with creation disabled, then enable the settings described in
[configuration](configuration.md#create-a-self-hosted-gateway-from-turnstile). Confirm the managed
identities' effective permissions and real worker execution, not merely application availability.
The endpoint must be reachable through HTTPS from the API and Control-plane applications.

Feature acceptance must start with the generated Gateway absent from APIM and create it through
Turnstile. Precreating a Gateway outside the application and attaching it proves only the legacy
association workflow. A generic package-only functional validation does not authorize these RBAC
or APIM resource changes; use a separately reviewed, exact-target infrastructure/feature plan.
Retain existing APIM resources, containers, application state and financial history.

## Budget execution cutover

The atomic budget protocol is not activated by an application update. Keep all new execution flags
off until migration `010_budget_execution_protocol`, compatible API/Telemetry/Control Plane packages,
and the Observer image have been verified. The Observer build uses an isolated allowlist of its four
runtime files and three shared standard-library completion modules; its version digest includes
those modules. Do not build from the adapter directory alone or upload a whole working tree.

For an existing installation, use an explicitly authorized maintenance plan bound to exact resource
IDs, source/package hashes, old policy revisions and ETags. Preserve authentication, model access,
TPM, historical usage, applied migration checksums and current budgets. Missing managed-identity
roles or private connectivity require a separate infrastructure review, not a feature-flag workaround.

1. Record the current parent and operation policies, all retained revisions, reader versions, active
  work and per-scope financial counters. Verify that each application can reach the existing Table
  with its own managed identity and only its required access.
2. Apply only the approved new migration and deploy compatible readers/writers with flags disabled.
  Confirm five Telemetry functions are indexed and the real worker can run, not just that its site
  reports Running. Preserve the existing always-on policy.
3. Prepare an explicit epoch, model counting contracts and disabled scope seeds. Use
  `uv run python -m scripts.prepare_budget_execution --help` for offline candidate rendering; this
  tool writes local artifacts only and refuses to generate an active cutover.
4. Fence old admissions across every reachable revision, drain in-flight requests and telemetry,
  and compare exact old confirmed balances. Outstanding or conservatively charged legacy
  reservations block scope initialization. Seed each opening balance once, never by resetting
  history. A stale readback cannot authorize the cutover.
5. Validate the exact canonical execution parent and shared fence with its prepared validation
  scope. Update only the reviewed policy resources using their exact ETags and read all content
  back. Never replace every `executionPlan` variable: the native-count apply branch is distinct
  from the initial plan. Retain all previous revisions without admitting unfenced old traffic.
6. Activate only after scope balances, compatible readers and all policy readbacks agree. Verify
  request, APIM correlation, receipt, formal event, database settlement task and Table S/A counters
  for the same attempt. Errors and interrupted streams must preserve outstanding charges.

Publication snapshots bind epoch, model identity, route digest and counting contracts. A normal
publication cannot upgrade an incompatible parent, and rollback cannot reinstate a legacy parent
under an execution fence. Returning to old admission requires its own drained, financially verified
transition; switching a flag off is not a rollback procedure.

The maintained operator entry points are `scripts/prepare_budget_execution.py`,
`scripts/budget_execution_upgrade.py` and `scripts/install_budget_execution.py`. Inspect each
command before preparing an approved cutover:

```bash
uv run python -m scripts.prepare_budget_execution --help
uv run python -m scripts.budget_execution_upgrade --help
uv run python -m scripts.install_budget_execution --help
```

Claude Code validation requires an already registered native Messages model and the actual gateway
subscription header. Set the published alias through `ANTHROPIC_MODEL`, preserve normal client
behavior, disable retries and never replay an unknown outcome. Bare mode, model-name substitution,
thinking rewrites and successful checks against another environment are not acceptance evidence.

## Choose the v1.1 deployment path

| Your installation | Use | Keep or create |
| --- | --- | --- |
| Turnstile v1.0 is already installed | [Upgrade an existing installation](#upgrade-v10-to-v11) | Keep the original parameter file, secret state, outputs, database, ledger, APIM, identities and history. |
| No Turnstile installation exists | [Deploy from zero](#deploy-v11-from-zero) | Create a new prefix, resource group, state and platform. APIM reuse is an explicit alternative, not the default. |

An application ZIP update alone does not install missing APIM operations or grant the API
permission to update the ledger. Conversely, applying infrastructure alone does not update
the API or Control-plane code. Complete both parts of the selected path.

### Upgrade v1.0 to v1.1

1. Record the deployed version, package hashes, running/stopped application states, migration
  checksums, current APIM revision, model assignments and budget/usage totals. Retain the
  original public parameters, private deployment state and matching outputs. Back up the
  database through the installation's normal backup procedure. Do not regenerate encryption
  keys, bootstrap another Owner, or point at another installation's outputs.
2. Check out the reviewed v1.1 candidate and install its locked dependencies. Schedule a
  maintenance window, drain publications, release operations and old telemetry consumers,
  and exclude concurrent configuration changes. Follow the [APIM upgrade](#incremental-apim-infrastructure-upgrade)
  plan/apply sequence if the fixed image operation or parent contract is missing. That
  versioned upgrade preserves existing text routes and subscriptions; it is not APIM bootstrap.
3. Apply [immediate model-access configuration](#immediate-model-access-upgrade) to every API
  that saves People permissions. Reuse the exact ledger already read by APIM and written by
  Telemetry. Do not create an empty replacement table: it would lose the current enforcement
  state. The template changes only three API settings and Table-scoped identity access.
4. Apply only pending numbered migrations and deploy the v1.1 API, Telemetry and Control-plane
  packages using the existing deployment mechanism. The public `scripts.deploy plan` and
  `deploy` commands accept the **original** `--parameters`, `--state`, and Owner input; their
  saved outputs suppress APIM bootstrap. Review their complete what-if before using them:
  they reconcile the platform, not just application code. For a package-only rollout, retain
  the installation's existing package deployment process and apply the two explicit
  infrastructure upgrades separately. Never replay the full platform solely to fix permissions.
5. Restore the recorded application states and complete the [verification checklist](#verify).
  Confirm prior migration checksums, subscriptions, model routes, budgets and historical usage
  remain intact. Test an existing client as well as the newly installed features.

For installations predating event-driven Publisher delivery, the same `plan` and `deploy`
commands also reconcile [publisher-work-upgrade.bicep](../infra/publisher-work-upgrade.bicep)
when the saved outputs lack `publisherQueueOrigin`. Review the resource-group what-if:
only the existing Control-plane host storage's `publisher-work` queue and the original API
identity's queue-scoped Storage Queue Data Message Sender assignment belong in this increment.
The deploy command saves the resulting queue origin before uploading application packages,
so a subsequent run uses that binding. Keep the original API principal ID and Control-plane
storage settings available; do not substitute telemetry storage or another installation's state.
`--complete-installation` resumes unfinished stages; it does not reinstall a completed fixed
program and is not required for this queue upgrade.

Keep images disabled and the evidence-v2 cutoff unchanged during the ordinary upgrade.
Enabling images or setting the one-time future cutoff requires the separate
[image/evidence procedure](#image-and-evidence-upgrade-boundary). Do not move an existing cutoff.
Databricks OAuth also remains disabled by default. Installing v1.1 does not grant the APIM
identity access to a Databricks Workspace or any provider account.

Application readiness is an API/Control-plane package change. A new Application must not be
reported ready until its APIM subscription is usable on the data plane; an ARM `active` state
alone is insufficient. Do not rotate existing Application keys as an upgrade workaround.

### Deploy v1.1 from zero

Follow [Prerequisites](#prerequisites), [Prepare public parameters](#prepare-public-parameters),
[Preview](#preview) and [Deploy](#deploy) below with new state and a unique resource prefix.
Do not reuse the v1.0 secret state or database for a clean installation. Verify regional
availability and capacity for PostgreSQL 16, separate Flex Consumption Functions and the
default StandardV2 APIM before provisioning. APIM creation can take substantially longer than
deploying the application packages.

The main template creates the ledger account/table and supplies `LEDGER_SYNC_ENABLED=true`,
`LEDGER_TABLE_ENDPOINT` and `LEDGER_TABLE_NAME` to the API. It grants that API's managed
identity Storage Table Data Contributor on the **new Table**, with dependencies on the new
identity and table. No separate model-access upgrade template is required for this path.

The initial database has no customer models, connections or usage. Sign in as the initial
Owner, create a provider Connection, publish an existing upstream deployment, assign model
access and then test invocation. An unconfigured policy and an explicit empty policy are
different; empty means deny all. Configure real production budgets before admitting client
traffic. A healthy homepage is not proof that publication, identity, permissions or billing work.

For Databricks, use the HTTPS Workspace root, an existing supported serving endpoint and
the managed identity of the **selected APIM**, not the Turnstile API identity. A Workspace
administrator must register/authorize that identity and grant the required serving-endpoint
access. Managed identity is the default; OAuth M2M requires its explicit deployment capability
and scoped APIM Credential Manager permissions. Neither method creates upstream endpoints.
The supported Databricks publication path is native Anthropic chat/streaming, not image
generation or an assumption of every OpenAI-compatible operation.

Foundry text, governed images, Decision models and an OpenAI-compatible provider have separate
model and credential prerequisites. New installations enable image generation and the Decision
API in the gateway program; an installation created before this release enables them with
[`enable-capabilities`](#enable-decision-and-image-generation). Publishing an image model still
requires an existing Foundry image deployment and consent for paid probes.
Publication probes also consume upstream
requests; include them when choosing a validation budget. Never enable an upstream provider's
local-key authentication or weaken networking merely to complete installation.

### Control-plane host storage networking

New installations provision the Control-plane Function's own host storage with public network
access disabled, managed-identity authentication and Blob, Queue and Table private endpoints.
These endpoints are distinct from the telemetry storage endpoints. The existing platform private
DNS zones are linked to the Function VNet and receive records for this specific storage account.

For an older installation, use
[control-plane-storage-network-upgrade.bicep](../infra/control-plane-storage-network-upgrade.bicep).
Select the storage account named by that Function's `AzureWebJobsStorage__accountName`, its existing
resource group, VNet and private endpoint subnet. The three platform storage private DNS zones must
already exist in that resource group and be linked to the Function VNet. The upgrade reuses the
same private endpoint module as a fresh installation; it does not recreate the Function, storage,
VNet or resource group, change application settings, open public access or grant additional roles.
Review a subscription-scope what-if before deployment and require that only the selected account's
three private endpoints and their DNS zone groups are created.

After deployment, verify approved endpoint connections and the corresponding private DNS records,
then verify the `publisher-work` queue listener and the original publication's transition out of
`queued`. A Function App showing `Running` and indexed functions is not sufficient: a listener
can fail to acquire its host-storage lease while the application still reports `Running`.
Do not submit another publication to work around a task that has never been claimed.

### Immediate model-access upgrade

The API also needs network reachability to the ledger. With the default private ledger,
use [model-access-network-upgrade.bicep](../infra/model-access-network-upgrade.bicep) to add
an unused `snet-api` subnet delegated to `Microsoft.Web/serverFarms` and integrate the API
with the platform VNet. Review address-space overlap, private DNS links and the ledger private
endpoint first. The default subnet is `10.42.3.64/27`. This does not open the Storage firewall.

Regional VNet integration requires B1 or higher; F1 is not sufficient. The optional
`restoreFreePlanName` parameter restores one explicitly selected existing Free plan to B1
and incurs Basic-plan charges. Leave it empty to preserve a suitable existing plan. Verify
all apps hosted by that plan and review its what-if before opting in. Apply the network
template with the same explicit subscription and API resource group, before the settings
upgrade below. New installations already include this API subnet and VNet integration.

Use [model-access-upgrade.bicep](../infra/model-access-upgrade.bicep) only for existing API
Web Apps with system-assigned managed identities and an existing ledger. It supports multiple
API names in one resource group and a ledger in another resource group in the same subscription.
Repeat for any other API resource group. Verify the endpoint/table against **both** APIM's
current policy and Telemetry's settings before applying; a successful grant on the wrong table
does not synchronize permissions.

Create a private parameter file at `.turnstile/model-access-upgrade.parameters.json`:

```json
{
  "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
  "contentVersion": "1.0.0.0",
  "parameters": {
   "apiNames": { "value": ["<existing-api-name>"] },
   "ledgerResourceGroupName": { "value": "<existing-ledger-resource-group>" },
   "ledgerStorageAccountName": { "value": "<existing-ledger-account>" },
   "ledgerTableName": { "value": "<existing-ledger-table>" }
  }
}
```

Use an identity allowed to update the selected API settings and create role assignments on
the exact Table. If the groups differ, it also needs deployment permission in the ledger group.
Review the resource IDs and reject Delete, storage creation or any unexpected write:

```bash
export SUBSCRIPTION_ID='<subscription-id>'
export API_RESOURCE_GROUP='<existing-api-resource-group>'
uv run python - <<'PY'
import json
import os
import subprocess
import tempfile
from pathlib import Path

subscription = os.environ["SUBSCRIPTION_ID"]
group = os.environ["API_RESOURCE_GROUP"]
document = json.loads(Path(".turnstile/model-access-upgrade.parameters.json").read_text())

def read_settings(api_name):
  resource = f"/subscriptions/{subscription}/resourceGroups/{group}/providers/Microsoft.Web/sites/{api_name}"
  result = subprocess.run([
    "az", "rest", "--subscription", subscription, "--method", "post",
    "--url", f"https://management.azure.com{resource}/config/appsettings/list?api-version=2024-11-01",
    "--headers", "Accept=application/json", "--output", "json",
  ], check=True, capture_output=True)
  return json.loads(result.stdout)["properties"]

snapshots = {name: read_settings(name) for name in document["parameters"]["apiNames"]["value"]}
document["parameters"]["currentApiSettings"] = {"value": snapshots}
with tempfile.TemporaryDirectory(prefix="model-access-", dir=".turnstile") as directory:
  parameter_file = Path(directory) / "parameters.json"
  with os.fdopen(os.open(parameter_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
    json.dump(document, stream)
  arguments = [
    "--subscription", subscription, "--resource-group", group,
    "--name", "model-access-v1-1", "--template-file", "infra/model-access-upgrade.bicep",
    "--parameters", "@" + str(parameter_file), "--mode", "Incremental",
  ]
  subprocess.run(["az", "deployment", "group", "what-if", *arguments,
          "--result-format", "ResourceIdOnly"], check=True)
  with open("/dev/tty", encoding="utf-8") as terminal:
    print("After reviewing exact API/Table changes, type upgrade: ", end="", flush=True)
    confirmation = terminal.readline().strip()
  if confirmation != "upgrade":
    raise SystemExit("Cancelled without deployment")
  if any(read_settings(name) != settings for name, settings in snapshots.items()):
    raise SystemExit("App Settings changed after preview; repeat from a fresh snapshot")
  subprocess.run(["az", "deployment", "group", "create", *arguments,
          "--output", "none"], check=True)
PY
```

The caller reads current App Settings immediately before preview and supplies them through
the `currentApiSettings` secure object, keyed by API name. The temporary parameter file has
mode `0600`, is removed on exit, and must not be copied into Git or validation evidence.
Run this example in an interactive macOS/Linux terminal; confirmation is read from `/dev/tty`
because the here-document already supplies Python's standard input. Without a terminal, it
stops before deployment.
Do not pass settings as command-line values or handcraft an empty snapshot. Reading the same
`appsettings` resource inside its own ARM write creates a circular dependency.
The template merges only the three ledger values. It does not export secrets, change other
settings, create storage, or modify networks.
Keep configuration writers excluded until readback completes. The Table role uses the same
deterministic name as a new deployment, avoiding duplicate grants on rerun. Its scope is
`.../storageAccounts/<account>/tableServices/default/tables/<table>`, never the storage
account, resource group or subscription. Configuration waits for the role deployment, but
Azure RBAC propagation must still be checked with the API identity before admitting traffic.

After restoring service, save a model grant, replace the allowed set, then revoke all models
for an authorized test person. Verify the affected ledger `M` rows for the current and next UTC
month contain the latest full UUID and alias set immediately after each save; deny-all must
retain `Configured=true` and `Models="||"`. Other users and budgets must remain unchanged. Check
a direct APIM client:
Invocation Test also reads PostgreSQL, so its success alone does not prove Desktop synchronization.

PostgreSQL commits before immediate projection. A ledger write failure preserves the saved
policy and emits `Model access saved but not projected`; the Telemetry timer retries from
canonical state. Do not report that warning as synchronization success, disable the timer,
or hide it with a frontend delay. A concurrent stale writer or an inaccessible Table still
requires diagnosis; local tests are not proof of Azure propagation or live concurrency.

## Prerequisites

- Azure CLI with an authenticated subscription context
- `uv` 0.9.18 or newer (the version CI uses) and Python 3.11 or newer. When `uv` cannot resolve the
  Linux x86-64 wheels (with `uv` 0.5.5 this happened for every package), packaging falls back to
  pip. The fallback uses your configured package index and checks installed versions against
  `uv.lock`, but not hashes.
- Node.js and npm versions accepted by `frontend/package.json`
- Permission to create the resource group and included resources
- Permission to create role assignments; use Owner, or Contributor plus User Access Administrator, at the target scope. The template assigns roles at subscription scope (see below), so that scope is the subscription.

The template gives the API and Control-plane managed identities `API Management Service Contributor`
at subscription scope, in addition to the platform resource group. They need it to manage an
existing APIM in another resource group and APIM instances added later in the console. It lets
these identities manage every APIM service in the subscription. To narrow it, deploy into a
dedicated subscription, or after installation remove the two subscription-scope assignments and
assign the same role on each APIM service the installation manages before adding it. Any later
deployment of `infra/main.bicep` recreates the subscription-scope assignments.

Docker is not required. The observer image is built remotely by Azure Container Registry.

## Prepare public parameters

Copy the example into the ignored `.turnstile` directory:

```bash
mkdir -p .turnstile
cp infra/main.parameters.example.json .turnstile/main.parameters.json
```

Set the resource prefix, resource group, Azure and PostgreSQL regions, APIM publisher email, and `bootstrapOwnerEmail`. New deployments provision a capacity-one `StandardV2` APIM by default. `entraClientId` and `entraAllowedEmailDomains` are optional; password Owner login works without Entra.

Fresh installations use the `legacy` directory by default
(`directoryEmptyInitializationAllowed=false`). To install with the `database` directory for
organization and permission management, set `directoryEmptyInitializationAllowed` to `true` in
`.turnstile/main.parameters.json`. This opt-in is only for a new, empty business database;
`scripts/deploy.py` supplies the matching core runtime digest. Existing installations must use
the reviewed directory upgrade described in
[Compatible Runtime Updates](#compatible-runtime-updates) instead.

`apimSkuName` accepts `StandardV2` or `Developer`. The gateway must reach the private ledger Table and route Key Vault: StandardV2 uses outbound virtual network integration, while Developer, which has no SLA, is injected into the platform virtual network in External mode on subnet `10.42.4.0/27`. Injection adds considerably to the deployment time and gives the gateway a new public IP address, so allowlist that address only after deployment completes. Basic v2 is not supported because it cannot reach private endpoints.

To run a clean end-to-end deployment without provisioning another APIM service, set all four `existingApimName`, `existingApimResourceGroupName`, `existingApimPrincipalId`, and `existingApimGatewayUrl` values. PostgreSQL and every other platform resource are still created from scratch. The deployment derives environment-unique API, path, product, subscription, logger, diagnostic-setting, and observer Named Value identifiers from `resourcePrefix`, so the shared APIM configuration does not overwrite another Turnstile environment.

Do not add passwords, keys, hashes, or connection strings to this file. The deployment command rejects secure parameter names in the public file.

Interactive deployment prompts for the initial Owner's chosen password. For automation, copy `infra/owner.credentials.example.json` to `.turnstile/owner.credentials.json`, use the same email as `bootstrapOwnerEmail`, choose the password, run `chmod 600`, and pass `--owner-credentials .turnstile/owner.credentials.json`. The plaintext is read only in process memory; state and ARM receive only its scrypt hash.

## Preview

```bash
az login
uv sync --frozen
uv run python -m scripts.deploy plan \
  --subscription <subscription-id> \
  --parameters .turnstile/main.parameters.json
```

The first preview asks for the initial Owner password twice and stores only its scrypt hash. It also creates independent random platform secrets in `.turnstile/deployments/<resource-group>.json` with mode `0600`. Repeated previews and deployments reuse that state.

The preview prints the count per change type and then one line per resource that would change, for example `  Create /subscriptions/.../roleAssignments/...`. Review the creates, role assignments and network resources there. `Unsupported` entries are role assignments for managed identities that the same deployment creates.

Before creating deployment state, the command verifies that the selected region supports Flex Consumption, that `Microsoft.App` is registered, and that the selected PostgreSQL region supports PostgreSQL 16 with the configured SKU and availability zone. If either service is unavailable, choose another location and run the preview again.

Review all creates, updates, unsupported previews, role assignments, and network settings. The script refuses every what-if containing a Delete change.

## Deploy

```bash
uv run python -m scripts.deploy deploy \
  --subscription <subscription-id> \
  --parameters .turnstile/main.parameters.json
```

The command runs these phases in order:

1. Re-run the platform what-if and require the exact confirmation `deploy`.
2. Provision the platform with publication and release workers disabled.
3. Build the frontend with the configured public Entra client ID.
4. Install exact Linux x86-64/Python 3.11 dependencies and create deterministic API, telemetry Function, and control-plane Function ZIPs.
5. Deploy the API and Function packages with short-lived Microsoft Entra authentication. Flex Functions use One Deploy, and SCM basic publishing credentials remain disabled.
6. Provision a Basic ACR and observer App Service on its own App Service plan, build the image remotely, and restart the observer. The default is one `P0v3` worker; set `observerPlanSkuName` and `observerPlanWorkerCount` in the deployment parameters when additional compute or horizontal capacity is required. The template imposes no SKU allowlist or maximum worker count; Azure validates SKU and capacity compatibility at deployment.
7. Run another no-delete what-if and enable the workers with the observer URL and APIM Named Value.
8. Verify API health, Function indexing, and real password Owner login.

Generated packages and deployment state remain under `.turnstile/deployments`. The script prints and stores only non-secret Azure outputs.

Fresh installations include the fixed `POST /images/generations` operation and the Decision
operation `POST /providers/microsoft/v1/systemone`. Both answer 503 until a model of that type
is published; creating them does not publish a model or authorize a provider call. Model
publications inherit the operations into their candidate revisions and replace only
model-specific policy. The Control-plane publisher does not need
`Microsoft.ApiManagement/service/apis/operations/write` to publish models.

## Initial Owner

The deployment command reads the password interactively and never sends plaintext to ARM. It deploys only the scrypt hash. API startup applies the schema and atomically creates the Owner only when `app_user` is empty; restarts and reruns do not reset the account. Enabled Owner accounts are immediately listed in People under the default AI Platform department so the bootstrap Owner can assign model access before generating gateway traffic. Member department placement still comes from attributed gateway usage.

To rotate a password later, run the existing account command from an authorized application execution context:

```bash
python -m backend.accounts <owner-email> --role owner
```

## Customer Foundry onboarding

The deployment output includes the APIM managed-identity principal ID. Turnstile does not grant it access to customer resources and does not create a Foundry project.

Use the authenticated web console to add the existing Foundry Project Endpoint and model deployment. The user does not enter model capabilities: Turnstile derives them from the provider protocol, including `chat`, `tools`, and `streaming` for OpenAI-family Foundry deployments. If the candidate probe lacks access, the publication pauses and displays the exact principal, resource endpoint, and `Cognitive Services User` role. An Azure user authorized on that Foundry account grants the role, then resumes the publication in the same dialog. Model access remains explicit; assign the new model to the intended people before using Invocation Test.

Creating connections or models through direct API calls does not count as frontend E2E evidence.

### Managed identity authorization

Enabling a managed identity and granting it Foundry access are separate operations. The API,
publisher Function and APIM have different identities. APIM authenticates the upstream model
request; use the **APIM principal ID returned by the pending publication**, not the API or
Function principal. The default project-endpoint profile uses the `https://ai.azure.com` audience
and declares `Cognitive Services User` (`a97b65f3-24c7-4388-baec-2e87135dc908`) on the existing
Foundry account. `Cognitive Services OpenAI User`, individual Responses actions and
`Foundry Agent Consumer` are not interchangeable authorization profiles for that route.

After account-owner approval, [foundry-managed-identity-access.bicep](../infra/foundry-managed-identity-access.bicep)
can apply that declared role. Supply the existing account's `resourceGroupName`, `accountName`
and the publication's `apimPrincipalId`. Run subscription-scope what-if with an explicit
subscription and deployment location, review that it creates only the intended account-scoped
role assignment, then apply the same template and parameters. This is an explicit customer
authorization step, never part of the default Turnstile deployment. The built-in role includes
account key access and broad Cognitive Services data access; review those permissions before
granting it. The template does not read or output keys, create a Foundry account, or change
networking or local authentication.

Read back the assignment and allow RBAC propagation before resuming the **same** publication.
Require its real Chat Completions, Responses and compact probes to pass and the publication to
reach `active`. A Running Function, successful role deployment, or a single Chat response is
not proof of completed model publication. Do not infer a particular missing permission from
a generic 403 alone.

### API-key alternative

For an explicitly authorized API-key connection, supply the Project Endpoint and a matching
same-account Inference Endpoint ending in `/openai/v1`; provide the key at the first model
publication. Turnstile transfers the encrypted one-time credential to a secret APIM Named Value
and does not return it in the registry. Never put it in a deployment parameter file or log.
The Foundry account must already permit local-key authentication. Do not enable it automatically
as a fallback. Connection endpoint and authentication identity are immutable: use normal
connection/publication operations to replace a failed MI configuration, retaining the original
publication history rather than rewriting its snapshot or bypassing its probes.

### Image and evidence upgrade boundary

Apply pending migrations `004_apim_usage_identity_guard`, `005_billable_request_lifecycle` and `006_versioned_budget_evidence` through the same authorized migration entry point before running the new packages. Do not edit or replay the earlier migrations. The upgrade adds guarded APIM attempt identity, a durable billable-request journal and versioned budget evidence without rewriting historical usage. Drain old consumers before introducing the new identity guard. PostgreSQL concurrency and upgrade safety require the database checks in [Testing](testing.md).

The API and Control-plane packages both require the pinned Pillow dependency for full image validation. The Control-plane artifact includes the public canonical parent policy at `policies/foundry-finops-policy.xml`; publication and image rollback read it through `CONTROL_PLANE_PARENT_POLICY_PATH`. The publisher verifies the live policy and its readback, and refuses incompatible image policies instead of transforming an unknown live template. Use the APIM infrastructure upgrade below before publishing image models on an older installation; do not rerun the bootstrap template against customer routing.

Keep `IMAGE_GENERATION_ENABLED=false` during an incompatible code or policy rollout.
Enable it only with matching packages and a verified Gateway program installed at setup or
through [`enable-capabilities`](#enable-decision-and-image-generation). Keep the evidence-v2 cutoff unset during the code and migration rollout; authorizing paid publication probes and scheduling the future evidence cutoff remain separate operational decisions. This upgrade does not provision a Foundry account or model, modify an upstream deployment, or grant new provider roles.

### Incremental APIM infrastructure upgrade

Existing installations skip APIM bootstrap when saved deployment outputs exist. Adding a
new operation to the fresh-install template therefore does not upgrade those installations.
The versioned `images-v2` infrastructure upgrade handles the fixed image route and the
image-aware parent contract independently of package deployment and database migrations.

Use the original public parameter file, secret state and matching `.outputs.json` on a
POSIX deployment host (Linux or macOS). Do not generate replacement state or copy another
installation's outputs. The exact APIM, API and maintenance applications are read from
those outputs; a missing API is an error, not permission to initialize it.

```bash
uv run python -m scripts.deploy plan-upgrade \
  --subscription <subscription-id> \
  --parameters .turnstile/main.parameters.json \
  --state .turnstile/deployments/<resource-group>.json
```

The preview snapshots the current revision, API configuration, every operation and every
operation policy. It creates a private plan under `<state-name>.upgrades/images-v2/`, beside
the original state. Plans can contain customer policy values; keep that directory private
and outside Git. The plan binds the exact targets and upgrade template/code hashes.
Preview performs ARM reads and what-if only, without changing platform secrets or resources.

Supported pre-image public parent policies are transformed structurally, preserving their
configured authentication, ledger, telemetry and text values. The transformed policy must
match the current reviewed public contract. An already compatible parent is unchanged.
An existing compatible image operation and its policy are preserved; a missing operation
or missing policy is initialized fail-closed. Unknown/custom parent policies, ambiguous
components and conflicting operation definitions stop automatic migration for explicit
review. No wholesale replacement of a customer's live parent is attempted.

Before applying, schedule a maintenance window and drain pending publications, rollback,
retention and Application provisioning work. Stop the API and Control-plane applications
so no new control-plane work can be submitted or processed. The upgrade verifies both
applications are `Stopped`; draining queued work and excluding other administrators or
deployment systems from this API remain operational prerequisites. Existing direct APIM
text traffic can continue, but the Turnstile web/API application is unavailable while stopped.

```bash
uv run python -m scripts.deploy upgrade \
  --subscription <subscription-id> \
  --parameters .turnstile/main.parameters.json \
  --state .turnstile/deployments/<resource-group>.json
```

The command confirms the saved plan, repeats a no-delete, exact-resource what-if, and uses
the deployment identity, not the Control-plane identity:

1. Clone the original API revision into a deterministic non-current upgrade revision.
2. Add only missing image infrastructure and update the reviewed parent policy in that candidate.
3. Read back the complete candidate; all original operation definitions and policies must remain unchanged.
4. Recheck the current revision and maintenance state, preview the exact release resource,
   and activate the verified candidate.
5. Read back the current revision before recording completion. Keep the original revision
   and all database publication/release history, models, credentials and subscriptions.

The upgrade does not edit shared roles, create resource groups or APIM services, restart
applications, enable images, run inference, set the evidence cutoff, or apply database
migrations. Continue the separately reviewed package/migration rollout and restore service
after the infrastructure upgrade. Ordinary `plan` and `deploy` reruns now reject a pending
APIM infrastructure upgrade before changing secrets or packages.

Retry the same `upgrade` command after a resolved interruption. The private journal and
deterministic revision identify owned work. A complete candidate is not rebuilt; a lost
promotion response is resolved by readback without another promotion. Nonterminal ARM
operations, unrelated revisions, changed live configuration or an unexpected candidate
policy stop recovery. Do not clear the journal or edit a plan to force acceptance.

During the same maintenance window, explicit infrastructure rollback is available:

```bash
uv run python -m scripts.deploy rollback-upgrade \
  --subscription <subscription-id> \
  --parameters .turnstile/main.parameters.json \
  --state .turnstile/deployments/<resource-group>.json
```

Rollback requires the recorded promotion and unchanged original/candidate snapshots. It
selects the retained original revision without deleting either revision or changing data.
After subsequent model publications or customer configuration changes, automatic rollback
is refused; review that later state instead of discarding it. Restoring old infrastructure
does not roll back application packages or migrations and is incompatible with enabling
new image functionality. Never clear or reschedule an already effective evidence-v2 cutoff.

### Enable Decision and image generation

Installations created with this release enable both capabilities in their gateway program.
The program of an earlier installation lists only `openai-v1` and `anthropic-messages` in
`supported_profiles`: the publication dialog then blocks image and Decision models, and a
publication that reaches the publisher fails with `gateway_capability_unavailable` before any
APIM write. Enable both on the installation's own APIM API with:

```bash
uv run python -m scripts.deploy enable-capabilities \
  --subscription <subscription-id> \
  --parameters .turnstile/main.parameters.json \
  --state .turnstile/deployments/<resource-group>.json
```

Run it after the new API and Control-plane packages are running and no model publication is in
progress. The command:

1. Signs in as the Owner (`--owner-credentials` or a prompt) and reads the approved program.
   When both capabilities are already present, it changes nothing.
2. Reads the live API through Azure Resource Manager and requires it to equal the approved
   program compiled by the current code. Otherwise it stops; wait for the Control-plane to
   refresh the program after the package rollout and run it again.
3. Saves a private plan under `<state-name>.upgrades/capabilities-v1/`, prints the profile and
   operation changes and asks for confirmation (`--yes` skips it).
4. Submits the upgrade to the Control-plane `cutover_gateway_program` function, which checks it
   again, adds the Decision operation, recompiles `images-generations` to route published image
   models, updates the parent policy with ETag preconditions and records the upgrade.
5. Reports success only after the recorded upgrade is read back through the Owner API.

The upgrade appends `openai-images` and `microsoft-decision` to `supported_profiles`, sets the
default image capacity and leaves every other program field, operation, route, model,
credential and subscription unchanged. It does not publish a model, call a provider or
authorize paid probes. If it is interrupted, run the same command again: it reuses the saved
plan, reads the current ETags and finishes the remaining writes. Model publications are not
processed until it completes. Gateways onboarded in the web console with this release are
already enabled. This command changes only the installation's own APIM API; it does not upgrade
gateways onboarded in the web console by an earlier release.

## Verify

1. Confirm the infrastructure deployment succeeded.
2. Confirm `/health` returns HTTP 200.
3. Confirm the served frontend asset belongs to the deployed package.
4. Confirm the migration ledger. The API container runs `python -m backend.migrate` before it starts and does not start if an applied migration's checksum changed, so `/health` returning HTTP 200 for the deployed package (steps 2 and 3) shows every packaged migration is recorded once with an unchanged checksum. Each migration applied by this deployment prints `applied <version>` in the API's log stream (`az webapp log tail --resource-group <resource-group> --name <api-app>`).
5. Confirm the bootstrapped Owner can sign in with a password.
6. Verify managed-identity role assignments at their intended resource scopes.
7. Complete the real workflow in [E2E Validation](e2e-validation.md).

## Reruns and recovery

Early PR35 installations may have recorded the older duplicate-prefix migration filenames.
Before using the canonical migration chain on one of those installations, enter a coordinated
maintenance window and inspect `uv run python -m backend.migrate --align-pr35-identities`.
The command is read-only unless `--apply` is supplied. After independently verifying the exact
database target, backup, complete migration checksums and proposed mapping, run the same command
with `--apply`, then apply pending migrations and update the compatible three-package runtime.
The alignment rejects unknown checksums and occupied target versions, and changes only approved
version names; checksums, application timestamps and business records are retained. Ordinary
startup does not perform identity alignment. Never use another installation's migration ledger.

The command is idempotent for the same parameter and state files. Keep the state file available: generating replacement platform keys during a rerun can invalidate database credentials, encrypted provider credentials, APIM subscriptions, and observer authentication.

If a phase fails, correct the reported cause and run the same command again. Every infrastructure phase repeats what-if and still refuses Delete changes. Use `--yes` only in controlled automation after separately reviewing `scripts.deploy plan`; it never bypasses the no-delete gate.

## Rollback

Retain the exact previously mounted package and its SHA-256 before each application deployment. A deployment record alone is insufficient; verify the mounted asset and health after rollback.
