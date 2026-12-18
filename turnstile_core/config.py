from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from .domain.application_access import MAX_TOKENS_PER_MINUTE
from .domain.budget_counting import (
    ApprovedModelCountContract,
    BudgetOperation,
    ModelRequestPolicyBinding,
    ProtocolRequestPolicy,
)
from .domain.budget_delegation import BudgetDelegationTarget, BudgetDelegationTrust
from .domain.directory import normalized_email
from .domain.image_profiles import DEFAULT_IMAGE_GENERATION_LIMITS, ImageGenerationLimits


class ApimUsageObserverConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: HttpUrl
    key_named_value: str = Field(
        min_length=1, max_length=127, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )

    @model_validator(mode="after")
    def require_secure_endpoint(self) -> ApimUsageObserverConfig:
        if (
            self.url.scheme != "https" or self.url.username is not None
            or self.url.password is not None or self.url.query is not None
            or self.url.fragment is not None or self.url.path not in {None, "", "/"}
        ):
            raise ValueError("APIM usage observer must be a credential-free HTTPS origin")
        return self


def core_runtime_digest(root: Path | None = None) -> str:
    root = root or Path(__file__).resolve().parent
    checksum = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" not in path.parts:
            checksum.update(path.relative_to(root).as_posix().encode())
            checksum.update(b"\0")
            checksum.update(path.read_bytes())
            checksum.update(b"\0")
    return checksum.hexdigest()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str | None = None
    data_backend: Literal["postgresql", "demo"] = "postgresql"
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )
    model_coefficients_json: str = '{"default":1.0}'
    credential_encryption_key: SecretStr | None = None
    credential_key_file: Path = Path(".turnstile/credential.key")
    log_analytics_workspace_id: str | None = None
    reconciliation_enabled: bool = True
    reconciliation_lookback_hours: int = Field(default=24, ge=1, le=168)
    reconciliation_safety_lag_minutes: int = Field(default=6, ge=1, le=120)
    cache_read_backfill_hours: int = Field(default=24 * 30, ge=24, le=24 * 90)
    cache_read_overlap_hours: int = Field(default=24, ge=1, le=168)
    # Budget ledger projected into Table Storage so the APIM admission check never
    # depends on this application.
    ledger_sync_enabled: bool = False
    budget_execution_enabled: bool = False
    budget_execution_target_ids: list[UUID] = Field(default_factory=list)
    budget_request_policies: dict[UUID, dict[BudgetOperation, ProtocolRequestPolicy]] = Field(
        default_factory=dict,
    )
    budget_model_request_policies: dict[UUID, dict[UUID, ModelRequestPolicyBinding]] = Field(
        default_factory=dict,
    )
    budget_approved_model_contracts: dict[UUID, dict[UUID, ApprovedModelCountContract]] = Field(
        default_factory=dict,
    )
    budget_delegation_targets: dict[UUID, BudgetDelegationTarget] = Field(default_factory=dict)
    budget_delegation_trust: dict[UUID, BudgetDelegationTrust] = Field(default_factory=dict)
    budget_settlement_enabled: bool = False
    budget_reservation_resolution_enabled: bool = False
    ledger_table_endpoint: str | None = None
    ledger_table_name: str = "TurnstileLedger"
    ledger_reservation_recovery_lag_minutes: int = Field(default=10, ge=6, le=120)
    ledger_reservation_finalization_lag_hours: int = Field(default=24, ge=1, le=168)
    production: bool = False
    image_generation_defaults: ImageGenerationLimits = Field(
        default_factory=lambda: DEFAULT_IMAGE_GENERATION_LIMITS
    )
    bootstrap_owner_email: str = ""
    bootstrap_owner_password_hash: SecretStr | None = None

    # --- APIM control plane --------------------------------------------------------
    # Disabled unless an operator explicitly provisions the isolated publisher Function
    # and grants its managed identity narrowly scoped APIM rights. None of these settings
    # is read on the inference path.
    control_plane_enabled: bool = False
    client_gateway_enabled: bool = False
    client_gateway_jwt_only_enabled: bool = False
    client_gateway_issuer: str = ""
    publisher_queue_origin: str | None = None
    publisher_api_origin: str | None = None
    publisher_availability_key: SecretStr | None = None
    publisher_bootstrap_target_id: UUID | None = None
    # v3 Router specs have no model facts writer and no runtime that executes them yet.
    model_router_v3_enabled: bool = False
    apim_target_registry_enabled: bool = False
    apim_legacy_target_compatibility_enabled: bool = False
    apim_gateway_profile_id: UUID | None = None
    self_hosted_gateway_enabled: bool = False
    self_hosted_gateway_provisioning_enabled: bool = False
    self_hosted_gateway_image: str = Field(
        default="mcr.microsoft.com/azure-api-management/gateway:2.12.1",
        pattern=(r"^mcr\.microsoft\.com/azure-api-management/gateway"
                 r"(?::[0-9]+\.[0-9]+\.[0-9]+|@sha256:[a-f0-9]{64})$"),
    )
    self_hosted_gateway_trusted_endpoints: dict[UUID, HttpUrl] = Field(default_factory=dict)
    multi_apim_target_rollout_enabled: bool = False
    gateway_publication_worker_enabled: bool = False
    gateway_release_worker_enabled: bool = False
    gateway_application_provisioning_enabled: bool = False
    gateway_application_key_management_enabled: bool = False
    azure_subscription_id: str | None = None
    apim_resource_group: str | None = None
    apim_service_name: str | None = None
    apim_principal_id: str | None = None
    databricks_oauth_enabled: bool = False
    apim_api_id: str = "turnstile-llm"
    apim_product_id: str = Field(default="finops-ai-consumers", min_length=1, max_length=255)
    apim_chat_completions_operation_id: str = "chat-completions"
    apim_responses_operation_id: str = "responses"
    apim_responses_compact_operation_id: str = "responses-compact"
    apim_messages_operation_id: str = "anthropic-messages"
    apim_count_tokens_operation_id: str = "anthropic-count-tokens"
    apim_models_operation_id: str = "anthropic-models"
    apim_gateway_url: str | None = None
    apim_dashboard_subscription_key: SecretStr | None = None
    apim_probe_subscription_key: SecretStr | None = None
    apim_probe_subscription_id: str = "turnstile-publisher-probe"
    apim_regression_model_key: str = ""
    controlled_gateway_bootstrap_api_resources: tuple[str, ...] = Field(default=(), max_length=8)
    apim_usage_observer_url: str | None = None
    apim_usage_observer_key_named_value: str | None = None
    apim_usage_observers: dict[UUID, ApimUsageObserverConfig] = Field(default_factory=dict)
    control_plane_lease_seconds: int = Field(default=180, ge=30, le=900)
    control_plane_parent_policy_path: Path = Path("policies/foundry-finops-policy.xml")
    # A normal publication advances through six leased steps. Thirty leaves propagation
    # headroom while still bounding a pathological crash loop.
    control_plane_max_attempts: int = Field(default=30, ge=6, le=60)
    control_plane_probe_request_limits: dict[
        UUID, Annotated[int, Field(ge=1, le=10_000, strict=True)]
    ] = Field(default_factory=dict)
    gateway_release_retention_count: int = Field(default=20, ge=2, le=1000)
    gateway_release_retention_days: int = Field(default=180, ge=1, le=3650)
    gateway_failed_release_retention_days: int = Field(default=30, ge=1, le=3650)
    gateway_release_protected_labels: list[str] = Field(
        default_factory=lambda: ["milestone", "rollback"]
    )
    gateway_application_default_monthly_token_limit: int = Field(
        default=100_000, ge=1
    )
    gateway_application_default_tokens_per_minute: int = Field(
        default=100_000, ge=1, le=MAX_TOKENS_PER_MINUTE,
    )

    @field_validator("gateway_application_default_tokens_per_minute", mode="before")
    @classmethod
    def validate_application_tpm_default(cls, value: object) -> object:
        if type(value) is int or (
            isinstance(value, str) and value.isascii() and value.isdecimal()
        ):
            return value
        raise ValueError("Application TPM must be a positive integer")

    apim_subscription_agent_map: dict[str, dict[str, str]] = Field(
        default_factory=dict
    )

    # --- Sign-in -------------------------------------------------------------------
    # The client this deployment uses for Microsoft sign-in. A public identifier, not a
    # secret: it travels in every authorize URL. It is a default rather than a required
    # setting so a local checkout works without a .env, and overridable because test and
    # production may eventually not share a registration.
    #
    # There is no tenant id here, and that is not an omission. The app is registered
    # multi-tenant and the frontend authenticates against `/organizations`, so tokens are
    # issued by the *signer's* tenant rather than the one owning the registration --
    # `EntraTokenVerifier` checks the issuer against each token's own `tid`. A constant
    # here would have described only the registration's tenant and matched nobody else's.
    entra_client_id: str = ""
    # Which mail domains may sign in with Microsoft. Empty means "any domain in the
    # tenant", which is a much weaker rule than it looks -- the tenant can invite guests --
    # so it is deliberately not the default.
    entra_allowed_email_domains: list[str] = Field(
        default_factory=list
    )
    # Application sessions are role-bound because an Owner can change budgets, model
    # access and gateway credentials while a Member is primarily a reader/caller.
    member_session_ttl_hours: int = Field(default=24, ge=1, le=168)
    owner_session_ttl_hours: int = Field(default=12, ge=1, le=24)
    # `Secure` is dropped only when running without TLS, which locally is the difference
    # between a working cookie and a silently rejected one. It follows `production` rather
    # than being its own switch so a production deployment cannot forget to set it.
    session_cookie_name: str = "turnstile_session"

    auth_invitations_enabled: bool = False
    auth_invitation_url: str = ""
    auth_email_code_secret: SecretStr | None = None
    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_sender: str = ""
    smtp_username: str = ""
    smtp_password: SecretStr | None = None
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"

    delegated_invocation_tester_ids: list[str] = Field(default_factory=list)

    traffic_generation_budget_usd: float = Field(default=20.0, gt=0, le=20)
    traffic_max_requests: int = Field(default=500, ge=1, le=5000)
    traffic_max_output_tokens: int = Field(default=64, ge=1, le=512)
    traffic_price_ceiling_per_million_usd: float = Field(default=100.0, gt=0)
    migrations_dir: Path = Path("migrations")
    web_dist_dir: Path = Path("frontend/dist")

    @model_validator(mode="after")
    def require_usage_observer_for_control_plane(self) -> Settings:
        owner_email = self.bootstrap_owner_email.strip()
        owner_hash = self.bootstrap_owner_password_hash
        if bool(owner_email) != bool(owner_hash):
            raise ValueError(
                "BOOTSTRAP_OWNER_EMAIL and BOOTSTRAP_OWNER_PASSWORD_HASH "
                "must be configured together"
            )
        if owner_email and "@" not in owner_email:
            raise ValueError("BOOTSTRAP_OWNER_EMAIL must be an email address")
        observer_url = (self.apim_usage_observer_url or "").strip()
        observer_key = (self.apim_usage_observer_key_named_value or "").strip()
        if bool(observer_url) != bool(observer_key):
            raise ValueError(
                "APIM usage observer URL and key Named Value must be configured together"
            )
        if self.control_plane_enabled and not observer_url and not self.apim_usage_observers:
            raise ValueError("The enabled control plane requires an APIM usage observer")
        if self.client_gateway_jwt_only_enabled and not self.client_gateway_enabled:
            raise ValueError("JWT-only user access requires CLIENT_GATEWAY_ENABLED")
        if self.client_gateway_enabled:
            issuer = urlsplit(self.client_gateway_issuer)
            if (self.directory_source != "database" or not self.database_url
                or not self.ledger_table_endpoint):
                raise ValueError(
                    "User gateway authorization requires its database directory and ledger",
                )
            if (issuer.scheme != "https" or not issuer.hostname
                or issuer.username or issuer.password
                or issuer.path or issuer.query or issuer.fragment):
                raise ValueError("User gateway issuer must be an exact trusted HTTPS origin")
        if (
            self.organization_management_enabled
            or self.directory_sync_enabled
            or self.directory_identity_projection_enabled
        ) and self.directory_source != "database":
            raise ValueError("Directory capabilities require DIRECTORY_SOURCE=database")
        if (
            self.production
            and self.directory_source == "database"
            and not self.directory_expected_core_digest
        ):
            raise ValueError("Production directory mode requires DIRECTORY_EXPECTED_CORE_DIGEST")
        if (
            self.directory_expected_core_digest
            and self.directory_expected_core_digest != core_runtime_digest()
        ):
            raise ValueError(
                "Mounted directory runtime does not match DIRECTORY_EXPECTED_CORE_DIGEST"
            )
        return self

    @model_validator(mode="after")
    def require_invitation_configuration(self) -> Settings:
        if not self.auth_invitations_enabled:
            return self
        if (
            not self.database_url or self.directory_source != "database"
            or not self.organization_management_enabled
        ):
            raise ValueError("Invitations require persistent organization management")
        self.smtp_host = self.smtp_host.strip()
        self.smtp_sender = normalized_email(self.smtp_sender)
        if not self.smtp_host or any(char in self.smtp_host for char in "\r\n"):
            raise ValueError("SMTP_HOST must be configured")
        if bool(self.smtp_username) != bool(self.smtp_password):
            raise ValueError("SMTP_USERNAME and SMTP_PASSWORD must be configured together")
        if (
            self.auth_email_code_secret is None
            or len(self.auth_email_code_secret.get_secret_value()) < 32
        ):
            raise ValueError("AUTH_EMAIL_CODE_SECRET must contain at least 32 characters")
        if self.smtp_security == "none" and (
            self.production or self.smtp_host not in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ValueError("Unencrypted SMTP is only allowed for local loopback testing")
        invitation = urlsplit(self.auth_invitation_url)
        local = (
            not self.production and invitation.hostname in {"localhost", "127.0.0.1", "::1"}
            and invitation.scheme == "http"
        )
        if (
            not invitation.hostname or invitation.username or invitation.password
            or invitation.path != "/register" or invitation.query or invitation.fragment
            or (invitation.scheme != "https" and not local)
            or any(char in self.auth_invitation_url for char in "\r\n")
        ):
            raise ValueError("AUTH_INVITATION_URL must be the instance's HTTPS /register page")
        return self

    @model_validator(mode="after")
    def require_target_registry_for_extended_gateway_features(self) -> Settings:
        if self.self_hosted_gateway_provisioning_enabled and not self.self_hosted_gateway_enabled:
            raise ValueError("Gateway creation requires Self-hosted Gateway support")
        if not self.apim_target_registry_enabled and (
            self.self_hosted_gateway_enabled or self.multi_apim_target_rollout_enabled
            or self.self_hosted_gateway_trusted_endpoints or self.apim_usage_observers
        ):
            raise ValueError("Extended Gateway features require the APIM target registry")
        if (self.apim_target_registry_enabled and self.apim_gateway_profile_id is None
                and (self.apim_usage_observer_url or self.apim_legacy_target_compatibility_enabled)
                and self.legacy_apim_identity is None):
            raise ValueError("Legacy APIM configuration requires an explicit target identity")
        for endpoint in self.self_hosted_gateway_trusted_endpoints.values():
            if (endpoint.scheme != "https" or endpoint.username is not None
                    or endpoint.password is not None or endpoint.query is not None
                    or endpoint.fragment is not None):
                raise ValueError("Trusted Gateway endpoints must be credential-free HTTPS URLs")
        return self

    @property
    def legacy_apim_identity(self) -> tuple[str, str, str, str] | None:
        values = tuple((value or "").strip().casefold() for value in (
            self.apim_resource_group, self.apim_service_name, self.apim_api_id,
        ))
        if not all(values):
            return None
        try:
            subscription_id = str(UUID((self.azure_subscription_id or "").strip()))
        except ValueError:
            return None
        return subscription_id, values[0], values[1], values[2]

    def usage_observer_for(self, gateway_profile_id: UUID) -> tuple[str | None, str | None]:
        observer = self.apim_usage_observers.get(gateway_profile_id)
        if (observer is None and gateway_profile_id == self.apim_gateway_profile_id
                and (self.apim_usage_observer_url or "").strip()):
            observer = ApimUsageObserverConfig.model_validate({
                "url": self.apim_usage_observer_url,
                "key_named_value": self.apim_usage_observer_key_named_value,
            })
        if observer is None:
            return None, None
        return str(observer.url).rstrip("/"), observer.key_named_value

    @model_validator(mode="after")
    def require_budget_execution_dependencies(self) -> Settings:
        selected = set(self.budget_execution_target_ids)
        if not self.budget_delegation_targets.keys() <= selected:
            raise ValueError("Delegation targets must be explicitly enabled execution targets")
        if not self.budget_delegation_trust.keys() <= selected:
            raise ValueError("Delegation trust must be bound to enabled execution targets")
        if selected and not self.budget_execution_enabled:
            raise ValueError("Budget execution targets require the execution reader gate")
        if self.budget_request_policies and not self.budget_execution_enabled:
            raise ValueError("Budget request policies require the execution reader gate")
        if self.budget_model_request_policies and not self.budget_execution_enabled:
            raise ValueError("Model request policies require the execution reader gate")
        if self.budget_approved_model_contracts and not self.budget_execution_enabled:
            raise ValueError("Approved model contracts require the execution reader gate")
        if any(
            model_id != approved.contract.model_id
            for contracts in self.budget_approved_model_contracts.values()
            for model_id, approved in contracts.items()
        ):
            raise ValueError("Approved model contract identity does not match its key")
        if (selected and self.apim_legacy_target_compatibility_enabled
            and self.apim_gateway_profile_id in selected):
            raise ValueError("Budget execution requires a separately adopted schema-two target")
        if (self.budget_settlement_enabled or self.budget_reservation_resolution_enabled) and (
            not self.budget_execution_enabled or not (self.ledger_table_endpoint or "").strip()
            or self.data_backend != "postgresql"
        ):
            raise ValueError("Budget settlement requires enabled execution, PostgreSQL and Table")
        return self

    @field_validator("delegated_invocation_tester_ids")
    @classmethod
    def normalize_delegated_invocation_tester_ids(cls, values: list[str]) -> list[str]:
        normalized = [value.strip().casefold() for value in values]
        if any(not value or "@" not in value for value in normalized):
            raise ValueError("delegated invocation tester IDs must be email addresses")
        if len(normalized) != len(set(normalized)):
            raise ValueError("delegated invocation tester IDs must be unique")
        return normalized

    def session_ttl_hours_for(self, role: str) -> int:
        return (
            self.owner_session_ttl_hours
            if role == "owner"
            else self.member_session_ttl_hours
        )

    @property
    def model_coefficients(self) -> dict[str, float]:
        values = json.loads(self.model_coefficients_json)
        if not isinstance(values, dict):
            raise ValueError("MODEL_COEFFICIENTS_JSON must be an object")
        return {str(key): float(value) for key, value in values.items()}

    image_generation_enabled: bool = True

    directory_source: Literal["legacy", "database"] = "legacy"

    directory_empty_initialization_allowed: bool = False

    organization_management_enabled: bool = False

    directory_sync_enabled: bool = False

    directory_identity_projection_enabled: bool = False

    directory_protocol_version: int = Field(default=1, ge=1, le=1)

    directory_expected_core_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    directory_managed_identity_tenant_id: str | None = None

    directory_deployment_cloud: Literal["public", "usgov", "china"] = "public"

    entra_allowed_tenant_ids: list[str] = Field(default_factory=list)

    @field_validator("directory_expected_core_digest", mode="before")
    @classmethod
    def empty_directory_digest(cls, value: object) -> object:
        return None if value == "" else value


@lru_cache
def get_settings() -> Settings:
    return Settings()
