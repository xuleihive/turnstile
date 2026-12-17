<p align="right">
   <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
   <a href="https://turn-stile.com">
      <img src="frontend/public/turnstile.svg" width="96" height="96" alt="Turnstile logo">
   </a>
</p>

<h1 align="center">Turnstile</h1>

<p align="center"><strong>Governed AI access, spend, and operations through one self-hosted control plane.</strong></p>

<p align="center">
   <a href="https://github.com/xuleihive/turnstile/releases/tag/v1.5.5"><img alt="Turnstile release v1.5.5" src="https://img.shields.io/badge/release-v1.5.5-2f6fdd.svg"></a>
   <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-2f6fdd.svg"></a>
   <a href="#prerequisites"><img alt="Python 3.11 or newer" src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&amp;logoColor=white"></a>
   <a href="#prerequisites"><img alt="Node.js 20.19.x or 22.12 and newer" src="https://img.shields.io/badge/Node.js-20.19.x%20%7C%2022.12%2B-339933?logo=node.js&amp;logoColor=white"></a>
   <a href="#deployment"><img alt="Built for Azure" src="https://img.shields.io/badge/Azure-API%20Management-0078D4?logo=microsoftazure&amp;logoColor=white"></a>
</p>

<p align="center">
   <a href="https://turn-stile.com">🌐 Website</a> ·
   <a href="https://turn-stile.com/docs">📚 Docs</a> ·
   <a href="https://github.com/xuleihive/turnstile/releases">Changelog</a> ·
   <a href="#local-setup">🛠️ Local setup</a> ·
   <a href="#deployment">🚀 Deployment</a> ·
   <a href="CONTRIBUTING.md">🤝 Contributing</a>
</p>

Turnstile is a self-hosted control plane for governed AI model access. It combines an Azure API Management gateway, token and cost telemetry, budgets, application access, model onboarding, release controls, and an operational web console.

For employee setup and administrator workflows, see the [enterprise plugin guides](docs/configuration.md#organization-management) (Simplified Chinese, with redacted screenshots).

> [!NOTE]
> **Turnstile v1.5.5** stops cutting requests without an output limit at 4,096 tokens, records usage for incomplete responses, and keeps non-ASCII names intact in the gateway and the English console. Version history and release details are maintained on the [website](https://turn-stile.com/docs) and in [GitHub Releases](https://github.com/xuleihive/turnstile/releases/tag/v1.5.5).

> [!IMPORTANT]
> The included infrastructure templates deploy only the Turnstile platform. They do not create an Azure AI Foundry project, deploy provider models, or preload customer connections and models. Operators connect their own Foundry or compatible provider resources after the platform is running.

<p align="center">
   <a href="docs/assets/product-model-graph.png">
      <img src="docs/assets/product-model-graph.png" width="100%" alt="Turnstile model management graph showing provider connections, models, and gateways">
   </a>
</p>
<p align="center"><sub>Model management graph across provider connections, models, and gateways.</sub></p>

## What's new in v1.5.5

Changes since v1.5.4 include:

- Requests without an output limit are no longer cut at 4,096 tokens. Models with a verified count contract use the model's output ceiling; models with an estimated contract, the default for models published in the console, forward no limit. Explicit limits are unchanged.
- Responses that end `incomplete`, streamed or not, now record their real token usage instead of zero.
- Chinese and other non-ASCII application, organization and department names no longer cause gateway 500 errors, and the English console no longer rewrites user-entered names.
- A person who is only assigned a model, with no monthly budget, no longer gets `503 budget_ledger_unavailable` on the first call. Changing an application's owner or model access re-projects published routers.
- The Observer App Service plan template no longer restricts the SKU or worker count; the default remains one `P0v3` worker. Upgrades must rebuild the Observer with the documented deployment upgrade.

## Core capabilities

- Provider-neutral model, runtime, and gateway registry
- APIM-backed OpenAI and Anthropic-compatible endpoints
- Event Hub ingestion with PostgreSQL-backed usage and cost analytics
- Monthly budgets, model access policies, and application attribution
- Managed provider connections and model registry APIs
- APIM native backend pools for failover, balanced, or weighted delivery
- Visual Model Intelligent Router with conditions, priority and weighted strategies, model-based decisions, fallback, and per-person access policies
- Versioned gateway releases, integrity checks, rollback, and protected releases
- Owner-only application subscription provisioning and key management
- Password-based and Microsoft Entra authentication
- AI FinOps with a FinOps Assistant and a directory-based Report Center grounded in stored telemetry ([design](docs/architecture.md))
- GitHub Copilot usage and governance integration (in active development)

> [!WARNING]
> The GitHub data source and GitHub Copilot integration are still under active development and are not production-ready. Enable them with care, and independently verify usage, cost, and governance data before relying on it for operational or financial decisions. If you only need FinOps for GitHub Copilot, see [OctoFinance](https://github.com/satomic/OctoFinance).

Existing capabilities include catalog and manual model pricing, connection/model discounts,
regional and context-tier prices, historical price snapshots, versioned model availability,
application subscription management, and USD/Token budget reservation and settlement.

An unavailable model switch means the deployment has not established the required Gateway
coverage; it does not mean the model has been stopped. Do not bypass this check. The availability
protocol requires compatible workers, migration 016, retained-Revision policies, primary Table
access, self-hosted node enrollment, and verified admission/recovery before use.

Start with the [documentation index](docs/README.md), [configuration reference](docs/configuration.md),
and [availability installation requirements](docs/deployment.md#model-availability-installation).
Existing installations must review the matching migrations and infrastructure steps; an application
ZIP upload is not a complete protocol upgrade.

## Architecture

Turnstile separates the inference data plane from its management plane. Clients call Azure API Management, which applies authentication, budget, and model-access policy before selecting a provider route. A response-aware observer emits metadata-only usage events to Event Hubs; Azure Functions persist and reconcile them in PostgreSQL. The FastAPI application and React console manage registry, governance, and release state without sitting on the provider request path. See [Architecture](docs/architecture.md).

## Repository layout

```text
backend/          FastAPI entry points, HTTP routes, and web-only services
turnstile_core/   Shared domain, persistence, integrations, and worker services
frontend/         React, TypeScript, Vite web application
functions/        Azure Functions for telemetry and control-plane work
infra/            Bicep modules, APIM policies, and deployment templates
migrations/       PostgreSQL migrations; 001 is the clean-install schema
contracts/        OpenAPI and Event Hub contracts
scripts/          Build and deployment staging utilities
tests/            Unit, contract, API, infrastructure, and source tests
docs/             Maintainer and operator documentation
```

## Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- Node.js 20.19.x or 22.12+ and npm
- PostgreSQL 16+
- Azure CLI with Bicep for Azure deployment
- For Azure deployment, outbound HTTPS from the deployment workstation to Azure, PyPI, and the npm registry (packaging downloads Linux Python wheels and frontend packages); set `HTTPS_PROXY` if a proxy is required
- An Azure subscription where you can create the platform resources
- Optional: a multi-tenant Microsoft Entra SPA registration
- Optional after deployment: an existing Azure AI Foundry project or another supported provider

## Local setup

1. Create local configuration:

   ```bash
   cp .env.example .env
   cp frontend/.env.example frontend/.env.local
   ```

2. Set `DATABASE_URL`, generate `CREDENTIAL_ENCRYPTION_KEY`, and configure Owner authentication as described in [Configuration](docs/configuration.md).

3. Install dependencies:

   ```bash
   uv sync --frozen
   npm --prefix frontend ci
   ```

4. Apply the clean-install schema to an empty PostgreSQL 16+ database:

   ```bash
   uv run python -m backend.migrate
   ```

5. If you use password authentication, create the first Owner account. The command prompts for a password of at least 12 characters:

   ```bash
   uv run python -m backend.accounts owner@example.com --role owner
   ```

6. Start the API and frontend in separate terminals:

   ```bash
   uv run uvicorn backend.api:app --host 127.0.0.1 --port 8000
   npm --prefix frontend run dev -- --host localhost --port 5173
   ```

7. Open <http://localhost:5173>.

The Vite server proxies `/api` and `/health` to `API_PROXY_TARGET`, which defaults to `http://127.0.0.1:8000`.

## Configuration

All runtime configuration is environment-based. Real `.env` files, deployment parameter files, keys, logs, packages, and generated output are ignored by Git.

- Root template: [`.env.example`](.env.example)
- Frontend template: [`frontend/.env.example`](frontend/.env.example)
- Full reference: [Configuration](docs/configuration.md)

Never reuse secrets across environments. Keep `CONTROL_PLANE_ENABLED`, publication workers, and key-management features disabled until their Azure identities and least-privilege roles are deployed.

## Development and testing

```bash
uv run ruff check backend turnstile_core scripts tests functions/telemetry/function_app.py functions/control_plane/function_app.py
uv run mypy backend turnstile_core scripts tests
uv run pytest -q
npm --prefix frontend run build
az bicep build --file infra/main.bicep
xmllint --noout infra/policies/foundry-finops-policy.xml
npx --yes @redocly/cli@2.38.0 lint contracts/openapi.yaml
git diff --check
```

In-memory repositories are used only for isolated unit tests. Integration and end-to-end claims must use a real Turnstile deployment and its configured Azure services. See [Testing](docs/testing.md#required-checks) and [E2E Validation](docs/e2e-validation.md).

## Deployment

The Bicep templates create Turnstile platform resources such as PostgreSQL, Event Hubs, Storage, Key Vault, Application Insights, Web App, Functions, and APIM integration. The deployment does not create an Azure AI Foundry project or provider model deployment.

For **Turnstile v1.5.5**, choose the matching deployment path:

- **Upgrading an existing installation:** review the [infrastructure and protocol upgrade requirements](docs/deployment.md#prepare-for-v14). Keep the original state, database, ledger, APIM, identities and history; apply pending migrations and the required infrastructure changes as well as the application packages.
- **Installing from zero:** follow the step-by-step [website deployment guide](https://turn-stile.com/docs/deployment) (repository reference: [fresh-install guide](docs/deployment.md#deploy-v11-from-zero)). Use a unique prefix and new state; a new StandardV2 APIM is the default. Provider models and credentials must already be available separately.

StandardV2 does not support self-hosted gateways. That optional feature requires a compatible
Developer or classic Premium APIM instance and its matching network configuration. Developer is
for evaluation, has no production SLA, and limits self-hosted gateways to one node. The platform
does not provision or operate the self-hosted gateway container host.

The quick start below is for a new installation. Do not replace an existing installation's state with a newly generated file.

1. Copy the public parameter example into an ignored file and set the subscription-independent values, including resource names, regions, publisher email, and `bootstrapOwnerEmail`:

```bash
mkdir -p .turnstile
cp infra/main.parameters.example.json .turnstile/main.parameters.json
```

Also add `"gatewayApplicationProvisioningEnabled": { "value": true }` to `parameters` if Turnstile will create Application subscriptions. The example omits it and the template default is `false`: **Add subscription** then returns “Application subscription provisioning is not enabled in this environment.” Set it before the first deployment: rerunning a completed installation does not apply a later change, and there is currently no verified way to change it afterwards. The deploy command sets `provisionControlPlane`, `controlPlaneEnabled`, `gatewayReleaseWorkerEnabled`, and `gatewayApplicationKeyManagementEnabled` itself; the `false` values in the example are not applied.

2. Sign in to Azure, select a subscription, and run the repository deployment command:

```bash
az login
uv sync --frozen
uv run python -m scripts.deploy deploy \
   --subscription <subscription-id> \
   --parameters .turnstile/main.parameters.json
```

The command prompts for the initial Owner password, runs a subscription-scope what-if, and requires the exact confirmation `deploy`. It stops on any Delete change. The what-if prints the count per change type (for example `What-if: Create=130, Unsupported=9` for a new installation) followed by one line per changed resource; `Unsupported` entries are role assignments for managed identities created by the same deployment. The template also assigns `API Management Service Contributor` to the API and Control-plane managed identities at subscription scope. It then provisions the platform and observer, builds immutable Linux x86-64 packages, deploys the API and Functions, installs the initial fixed routing program, and enables workers after their dependencies exist. Completion checks include the expected frontend version, Function indexing, password Owner login, and the initial model-publication baseline. These startup checks do not replace provider, routing, or financial acceptance tests in your environment. Generated secrets are stored only in `.turnstile/deployments/<resource-group>.json` with mode `0600`; back up that ignored file in an approved secret store.

For automation, copy `infra/owner.credentials.example.json` to `.turnstile/owner.credentials.json`, set the same email as `bootstrapOwnerEmail`, choose the password, run `chmod 600` on the file, and add `--owner-credentials .turnstile/owner.credentials.json`. Plaintext never enters Bicep or deployment state; only its scrypt hash is deployed.

After the Owner changes their password in User settings, supply the current password
for rerun verification or update that private credentials file. Keep the original
deployment state and bootstrap hash; reruns do not reset the existing account.

Use `scripts.deploy plan` for a preview without creating resources. See [Deployment](docs/deployment.md) for prerequisites, reruns, and recovery.

## Post-deployment model onboarding

A fresh Turnstile deployment automatically registers its platform-provisioned APIM instance during initial bootstrap, while starting with no customer provider connection, runtime, or business model.

1. Sign in with the password Owner created by the deployment command.
2. Verify the initial APIM instance in **Model Management → APIM instances** and confirm its fixed program is ready before publishing models. Additional APIM instances can be initialized through **Add APIM instance** when the configured identity has the required scoped permissions and the platform prerequisites are ready. Initialization grants the target APIM's managed identity access to the platform's Ledger Table, Route Table, Event Hub, and Credential Key Vault; network connectivity must also be configured.
3. In Model Management, add a connection to an existing Foundry project or supported provider, then choose Add Model for an existing provider deployment.
4. Optionally configure an APIM native backend pool for failover, balanced, or weighted routing.
5. Publish the gateway change and wait for candidate verification. For same-tenant Foundry managed identity, an authorization pause displays the exact APIM principal, `Cognitive Services User` role, and Foundry resource scope. Grant that role in Azure IAM, then resume verification in the dialog.
6. Run a small attributed invocation and confirm its telemetry record.

Turnstile never creates or modifies the customer Foundry project. The Azure user performing the IAM grant must already be authorized on that resource.

## Security

- No prompt or completion content is persisted in telemetry.
- Credentials are encrypted before database storage.
- Azure-hosted components use managed identity where supported.
- APIM roles are scoped to the smallest practical resource and action set, except `API Management Service Contributor`, which the API and Control-plane managed identities receive at subscription scope.
- Secret-bearing responses use `Cache-Control: no-store` and are never query-cached.
- Production cookies set the `HttpOnly` and `Secure` attributes and are role-bound.
- Local and generated configuration is excluded by `.gitignore`.

Review [Security](docs/security.md) before deployment.

## Known limitations

- PostgreSQL is required; there is no supported local or embedded production data store.
- APIM and Azure resource provisioning can take several minutes.
- Private networking, regional capacity, subscription quotas, provider permissions, and self-hosted gateway connectivity must be validated for each deployment. A successful application upload or health response alone does not establish a working model or budget path.
- For streamed responses where the APIM policy cannot capture a usage breakdown, token and cost records are initially incomplete. Reconciliation restores prompt and completion counts when gateway logs are available, but per-request cache usage remains unknown and resulting costs may remain lower bounds.

## Troubleshooting

See [Troubleshooting](docs/troubleshooting.md) for startup, authentication, database, APIM, observer, and telemetry diagnostics. Deployment failures are resumable: correct the reported cause and rerun the same `scripts.deploy deploy` command with the original private state file. For Azure CLI steps whose output it captures, such as what-if and template deployments, the command does not print the Azure CLI error output: if a step fails with only `Command '[az, …]' returned non-zero exit status 1`, check Azure CLI and Bicep directly (for example `az bicep build --file infra/main.bicep`) and the workstation proxy settings before rerunning. If the final readiness check fails with `The read operation timed out`, rerun the same command; the rerun rebuilds and redeploys every package.

## Documentation

The [documentation index](docs/README.md) covers the public installation, configuration,
complete migration chain and operator workflows. Internal design and acceptance archives are not
part of the public distribution.

| Guide | What it covers |
| --- | --- |
| [Documentation index](docs/README.md) | Entry point for operators and maintainers |
| [Architecture](docs/architecture.md) | Runtime boundaries, ownership, and data flow |
| [Configuration](docs/configuration.md) | Environment variables, authentication, and feature gates |
| [Organization Management](docs/configuration.md#organization-management) | Persistent directory, department delegation, reviewed Entra synchronization, initialization and upgrade |
| [Deployment](docs/deployment.md) | Azure provisioning, packaging, rollout, and verification |
| [Testing](docs/testing.md#required-checks) | Local, contract, infrastructure, and end-to-end validation |
| [Security](docs/security.md) | Threat boundaries, secret handling, and deployment controls |
| [Troubleshooting](docs/troubleshooting.md) | Database, authentication, APIM, telemetry, and startup checks |

## Contributing

Contributions should be focused, tested, and free of deployment secrets or customer data. Read [CONTRIBUTING.md](CONTRIBUTING.md) for the development workflow and [SECURITY.md](SECURITY.md) for responsible vulnerability reporting.

## License

Turnstile is released under the [MIT License](LICENSE). Third-party product names and trademarks shown in documentation or screenshots remain the property of their respective owners; their appearance does not imply endorsement.
