from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from ..config import Settings
from ..domain.client_gateway import GatewayUserGrantState, GatewayUserIdentity
from ..domain.directory import DirectoryPrincipal
from ..domain.models import EnterpriseEntityCatalog
from ..domain.storage_routes import FixedProgramInstallation, canonical_document
from ..integrations.apim_control_plane_contract import (
    PolicyCompilationError,
    RetryablePublicationError,
)
from ..integrations.apim_model_availability import compose_availability_parent
from ..integrations.client_gateway_policy import compose_gateway_user_policy
from ..integrations.router_table_projection import (
    native_user_router_documents,
    personal_router_program_ready,
    published_gateway_model_keys,
    published_router_bindings,
)
from ..persistence.client_gateway_store import (
    ClientGatewayStore,
    GatewayBindingError,
    GatewayPublicationUnavailable,
)
from ..persistence.repository import QueryRepository
from ..persistence.repository_support import (
    _managed_program_publication,
    _registered_program_installation,
)
from ..security import CredentialCipher
from .client_gateway_projection import GatewayUserGrantProjection
from .directory_catalog import catalog_for, directory_store

GATEWAY_AUTHORIZATION_FRESHNESS = timedelta(seconds=90)
JWT_ONLY_AUTHORIZATION_FRESHNESS = timedelta(seconds=60)
logger = logging.getLogger(__name__)


def gateway_user_installation(
    repository: QueryRepository, target_id: UUID,
) -> FixedProgramInstallation | None:
    gateways = repository.get_gateway_profiles([target_id])
    if len(gateways) != 1 or not gateways[0]["enabled"] or (
        gateways[0]["implementation"] != "apim"
    ):
        return None
    config = gateways[0].get("config") or {}
    publication = _managed_program_publication(
        repository.effective_gateway_publication(target_id),
        {**config, "fixed_route_program_upgrade_history": []},
    )
    if publication is None or publication["status"] != "active":
        return None
    descriptor = publication["resource_manifest"].get("fixed_route_program")
    if descriptor is None:
        return None
    installation = FixedProgramInstallation.model_validate_json(canonical_document(descriptor))
    approved: FixedProgramInstallation = _registered_program_installation(
        str(publication["id"]), installation, config,
    )
    return approved if approved.program.scope.target_id == str(target_id) else None


def gateway_user_program_ready(repository: QueryRepository, target_id: UUID) -> bool:
    return gateway_user_installation(repository, target_id) is not None


def configured_gateway_user_parent(source: str, target_id: UUID, settings: Settings) -> str:
    if not settings.client_gateway_enabled:
        return source
    assert settings.database_url and settings.ledger_table_endpoint
    store = ClientGatewayStore(settings.database_url, pool_min_size=0, pool_max_size=2)
    try:
        if not any(row["gateway_profile_id"] == target_id
                   and row.get("credential_version", 1) == 1
                   for row in store.gateway_authorizations()):
            return source
        signing = store.active_gateway_signing_key()
        if signing is None:
            raise PolicyCompilationError("User gateway verification key is not ready")
        public = dict(signing["public_key"])
    finally:
        store.close()
    return compose_gateway_user_policy(
        compose_availability_parent(source), issuer=settings.client_gateway_issuer,
        gateway_profile_id=target_id, public_keys=[public],
        ledger_endpoint=settings.ledger_table_endpoint, ledger_table=settings.ledger_table_name,
    )


class UserGatewayPublisher(Protocol):
    def ensure_user_gateway_jwt_api(
        self, *, installation: FixedProgramInstallation, signing_key_id: UUID,
        public_key: dict[str, Any],
        publication_guard: Callable[[str], AbstractContextManager[Callable[[], None]]],
    ) -> tuple[str, str]: ...

    def ensure_user_gateway_subscription(
        self, *, gateway_profile_id: UUID, grant_id: UUID, signing_key_id: UUID,
        primary_key: str, secondary_key: str,
    ) -> None: ...

    def activate_user_gateway_subscription(
        self, *, gateway_profile_id: UUID, grant_id: UUID, signing_key_id: UUID,
        primary_key: str, secondary_key: str,
    ) -> None: ...

    def retire_user_gateway_subscription(
        self, *, grant_id: UUID, primary_key: str, secondary_key: str,
    ) -> None: ...


def gateway_user_authorization(
    grant: dict[str, Any], principal: DirectoryPrincipal,
    linked_person: dict[str, Any] | None, catalog: EnterpriseEntityCatalog,
    *, now: datetime,
    allow_staging: bool = False,
) -> GatewayUserGrantState:
    staging = allow_staging and grant.get("credential_version", 1) == 2 and not grant["activated"]
    if (now.tzinfo is None or (not grant["activated"] and not staging) or grant["revoked"]
        or not grant["enabled"] or grant["expires_at"] <= now
        or grant["refresh_expires_at"] <= now or grant["status"] not in {
            "pending", "provisioning", "ready", "active",
        }):
        raise GatewayBindingError(401, "User gateway authorization is inactive")
    jwt_only = grant.get("credential_version", 1) == 2
    if staging and grant["expected_generation"] != grant["installation_generation"]:
        raise GatewayBindingError(409, "The staged installation authorization changed")
    if jwt_only and not staging and grant.get("active_grant") != grant["grant_id"]:
        raise GatewayBindingError(401, "The installation authorization changed")
    if (principal.account_id != grant["user_id"] or principal.role != grant["role"]
        or "user-plugin" not in principal.download_permissions):
        raise GatewayBindingError(403, "Personal client permission is unavailable")
    selection = grant["selection"]
    if not isinstance(selection, dict) or any(
        selection.get(field) != str(grant[column]) for field, column in (
            ("application_id", "application_id"), ("subscription_id", "source_subscription_id"),
            ("gateway_id", "gateway_profile_id"),
        )
    ):
        raise GatewayBindingError(409, "User gateway authorization binding changed")
    if (linked_person is None or linked_person["status"] != "active"
        or linked_person["manual_disabled"] or linked_person["source_disabled"]):
        raise GatewayBindingError(403, "An active linked person is required")
    person = next((row for row in catalog.users
                   if row.id == str(linked_person["governance_user_id"])), None)
    department = next((row for row in catalog.departments
                       if person is not None and row.id == person.parent_id), None)
    organization = next((row for row in catalog.organizations
                         if department is not None and row.id == department.parent_id), None)
    if person is None or department is None or organization is None:
        raise GatewayBindingError(403, "The active person attribution is unavailable")
    identity = GatewayUserIdentity(
        user_id=grant["user_id"], person_id=person.id, user_name=person.name,
        grant_id=grant["grant_id"], installation_id=grant["installation_id"],
        gateway_profile_id=grant["gateway_profile_id"], application_id=grant["application_id"],
        subscription_id=grant["subscription_id"],
        apim_subscription_id=grant["apim_subscription_id"],
        organization_id=organization.id, organization_name=organization.name,
        department_id=department.id, department_name=department.name,
        role=grant["role"], permission_revision=principal.permission_revision,
        user_revision=grant["user_revision"], grant_revision=grant["grant_revision"],
    )
    return GatewayUserGrantState(
        identity=identity, active=not staging,
        image_revision=grant["image_revision"], image_expires_at=grant["image_expires_at"],
        expires_at=min(
            min(now, grant.get("authorization_observed_at", now))
            + (JWT_ONLY_AUTHORIZATION_FRESHNESS if jwt_only else GATEWAY_AUTHORIZATION_FRESHNESS),
            grant["expires_at"],
                       grant["refresh_expires_at"]),
    )


def resolve_gateway_user_authorization(
    grant: dict[str, Any], repository: QueryRepository, settings: Settings,
    *, allow_staging: bool = False,
) -> tuple[GatewayUserGrantState, str]:
    assert settings.database_url
    directory = directory_store(settings.database_url)
    principal = directory.principal(grant["user_id"], grant["email"], grant["role"])
    state = gateway_user_authorization(
        grant, principal, directory.linked_person(grant["user_id"]),
        catalog_for(repository, settings), now=datetime.now(UTC),
        **({"allow_staging": True} if allow_staging else {}),
    )
    application = repository.get_gateway_application(grant["application_id"])
    source = next((
        row for row in repository.list_gateway_application_subscriptions([grant["application_id"]])
        if row["id"] == grant["source_subscription_id"]
        and row["gateway_profile_id"] == grant["gateway_profile_id"]
    ), None)
    if (application is None or application["status"] != "active" or application["system_managed"]
        or application["gateway_profile_id"] != grant["gateway_profile_id"]
        or source is None or source["state"] != "active" or not source["scope_exists"]):
        raise PolicyCompilationError("Original user application admission is unavailable")
    kind = grant["authorization_kind"]
    if ((kind == "owner" and state.identity.role != "owner")
        or (kind == "application_owner" and application.get("owner_id") not in {
            str(state.identity.user_id), grant["email"], state.identity.person_id,
        })):
        raise GatewayBindingError(403, "Original application ownership changed")
    registry = repository.registry()
    runtimes = {str(row["id"]): row for row in registry["runtimes"]}
    role_allowed_models = []
    for model in registry["models"]:
        runtime = runtimes.get(str(model["runtime_id"]))
        if (runtime is not None
            and str(runtime["gateway_profile_id"]) == str(state.identity.gateway_profile_id)
            and state.identity.role in model["allowed_roles"]
            and state.identity.role in runtime["allowed_roles"]):
            role_allowed_models.append(str(model["model_key"]))
    publication = repository.effective_gateway_publication(state.identity.gateway_profile_id)
    router_allowed_models: tuple[str, ...] = ()
    gateway = next(
        (row for row in registry.get("gateways", [])
         if str(row["id"]) == str(state.identity.gateway_profile_id)), None,
    )
    jwt_installation = gateway_user_installation(repository, state.identity.gateway_profile_id) if (
        grant.get("credential_version", 1) == 2 and grant.get("jwt_router_enabled") is True
    ) else None
    jwt_routers_ready = (
        jwt_installation is not None and jwt_installation.router_enabled
        and grant.get("jwt_source_program_digest") == jwt_installation.program.program_sha256
    )
    if jwt_routers_ready or personal_router_program_ready(
        publication, str(state.identity.gateway_profile_id),
        gateway.get("config") or {} if gateway is not None else {},
    ):
        assert publication is not None
        application_models = repository.list_gateway_application_model_access(
            [state.identity.application_id],
        )
        router_allowed_models = tuple(sorted({
            str(router.id) for router, _ in native_user_router_documents(
                repository.list_assigned_model_routers(state.identity.person_id),
                registry, str(state.identity.gateway_profile_id), state.identity.role,
                published_model_keys=published_gateway_model_keys(
                    repository, state.identity.gateway_profile_id, publication,
                ),
                published_bindings=published_router_bindings(
                    publication, str(state.identity.gateway_profile_id),
                ),
                allowed_model_ids=(
                    {str(row["model_id"]) for row in application_models
                     if row["model_id"] is not None} if application_models else None
                ),
            )
        }))
        role_allowed_models.extend(router_allowed_models)
    state = state.model_copy(update={
        "role_allowed_models": tuple(sorted(set(role_allowed_models))),
        "router_allowed_models": router_allowed_models,
    })
    return state, str(source["apim_subscription_id"])


class GatewayUserAuthorizationWorker:
    def __init__(
        self, store: ClientGatewayStore, repository: QueryRepository, settings: Settings,
        projection: GatewayUserGrantProjection, cipher: CredentialCipher,
        publisher: Callable[[UUID], UserGatewayPublisher],
    ) -> None:
        self.store, self.repository, self.settings = store, repository, settings
        self.projection, self.cipher, self.publisher = projection, cipher, publisher

    def _authorization(
        self, grant: dict[str, Any], *, staging: bool = False,
    ) -> tuple[GatewayUserGrantState, str]:
        if not self.settings.client_gateway_enabled or not gateway_user_program_ready(
            self.repository, grant["gateway_profile_id"],
        ):
            raise GatewayBindingError(409, "A verified fixed user gateway program is required")
        if grant.get("credential_version", 1) == 2:
            installation = gateway_user_installation(self.repository, grant["gateway_profile_id"])
            if (not self.settings.client_gateway_jwt_only_enabled or installation is None
                or (grant["status"] == "active" and grant.get("jwt_source_program_digest")
                    != installation.program.program_sha256)
                or (grant["status"] == "active" and bool(grant.get("jwt_router_enabled"))
                    != installation.router_enabled)):
                raise GatewayBindingError(409, "The verified JWT-only source program changed")
        return resolve_gateway_user_authorization(
            grant, self.repository, self.settings,
            **({"allow_staging": True} if staging else {}),
        )

    def _revoke(self, grant: dict[str, Any]) -> None:
        assert self.settings.database_url
        principal = directory_store(self.settings.database_url).principal(
            grant["user_id"], grant["email"], grant["role"],
        )
        if not self.store.begin_gateway_revocation(
            grant["grant_id"], grant["grant_revision"], grant["user_revision"],
            principal.permission_revision, grant["image_revision"],
        ):
            return
        revoked = self.projection.revoke(
            grant["grant_id"], grant["gateway_profile_id"],
            grant_revision=grant["grant_revision"], user_revision=grant["user_revision"],
            permission_revision=principal.permission_revision, now=datetime.now(UTC),
            image_revision=grant["image_revision"],
        )
        if revoked:
            if grant.get("credential_version", 1) == 2:
                completed = self.store.complete_gateway_revocation(
                    grant["grant_id"], grant["grant_revision"], grant["user_revision"],
                    principal.permission_revision, grant["image_revision"],
                    grant["projection_refresh_revision"],
                )
                if completed:
                    logger.info("Retired JWT-only grant %s", grant["grant_id"])
                return
            primary = self.cipher.decrypt(grant["primary_key_cipher"])
            secondary = self.cipher.decrypt(grant["secondary_key_cipher"])
            if not primary or not secondary:
                raise PolicyCompilationError("User gateway consumer credentials are unavailable")
            self.publisher(grant["gateway_profile_id"]).retire_user_gateway_subscription(
                grant_id=grant["grant_id"], primary_key=primary, secondary_key=secondary,
            )
            completed = self.store.complete_gateway_revocation(
                grant["grant_id"], grant["grant_revision"], grant["user_revision"],
                principal.permission_revision, grant["image_revision"],
                grant["projection_refresh_revision"],
            )
            if completed:
                logger.info(
                    "Retired user gateway binding grant=%s gateway=%s grant_revision=%s",
                    grant["grant_id"], grant["gateway_profile_id"], grant["grant_revision"],
                )

    def refresh_authorizations(self, *, grant_id: UUID | None = None) -> int:
        refreshed = 0
        grants = ([self.store.gateway_authorization(grant_id)] if grant_id is not None
                  else self.store.gateway_authorizations())
        for grant in grants:
            if grant is None:
                continue
            try:
                if grant.get("credential_version", 1) == 2 and not grant["activated"]:
                    self._authorization(grant, staging=True)
                    continue
                state, source = self._authorization(grant)
                self.projection.publish_application_binding(state.identity, source)
                self.projection.publish(state)
                self.projection.verify(state)
                refreshed += 1
            except GatewayBindingError:
                self._revoke(grant)
            except Exception:
                logger.error("User gateway projection is unavailable for %s", grant["grant_id"])
                raise
        return refreshed

    def run_once(
        self, worker_id: str, *, grant_id: UUID | None = None,
    ) -> dict[str, Any] | None:
        claimed = self.store.claim_gateway_binding(
            worker_id, **({"grant_id": grant_id} if grant_id is not None else {}),
        )
        if claimed is None:
            return None
        grant_id = claimed["grant_id"]
        grant = self.store.gateway_authorization(grant_id)
        try:
            if grant is None:
                raise GatewayBindingError(401, "User gateway authorization is unavailable")
            staging = grant.get("credential_version", 1) == 2 and not grant["activated"]
            state, source = self._authorization(grant, staging=staging)
            if (state.identity.grant_revision != claimed["claimed_grant_revision"]
                or state.identity.user_revision != claimed["claimed_user_revision"]):
                raise GatewayBindingError(409, "User gateway authorization changed")
            signing = self.store.active_gateway_signing_key()
            if signing is None:
                raise PolicyCompilationError("User gateway signing key is not ready")
            publisher = self.publisher(state.identity.gateway_profile_id)
            if grant.get("credential_version", 1) == 2:
                if not self.settings.client_gateway_jwt_only_enabled:
                    raise GatewayBindingError(409, "JWT-only access is not enabled")
                installation = gateway_user_installation(
                    self.repository, state.identity.gateway_profile_id,
                )
                if installation is None:
                    raise GatewayBindingError(409, "The verified user gateway is unavailable")
                endpoint, digest = publisher.ensure_user_gateway_jwt_api(
                    installation=installation, signing_key_id=signing["id"],
                    public_key=signing["public_key"],
                    publication_guard=self.store.gateway_publication_guard,
                )
                current = self.store.gateway_authorization(grant_id)
                if current is None:
                    raise GatewayBindingError(401, "JWT-only authorization was removed")
                refreshed, source = self._authorization(current, staging=staging)
                if refreshed.identity != state.identity:
                    raise GatewayBindingError(
                        409, "JWT-only authorization changed during publication",
                    )
                state = refreshed
                if not staging:
                    self.projection.publish_application_binding(state.identity, source)
                    self.projection.publish(state)
                    self.projection.verify(state)
                current = self.store.gateway_authorization(grant_id)
                if (current is None or self._authorization(
                    current, staging=staging,
                )[0].identity != state.identity):
                    raise GatewayBindingError(
                        409, "JWT-only authorization changed during publication",
                    )
                self.store.record_jwt_gateway(
                    grant_id, worker_id, endpoint, digest, installation.program.program_sha256,
                    signing["id"],
                    router_enabled=installation.router_enabled,
                )
                if not self.store.complete_gateway_binding(
                    grant_id, worker_id, claimed["claimed_grant_revision"],
                    claimed["claimed_user_revision"],
                ):
                    raise GatewayBindingError(409, "JWT-only publication lease was lost")
                return {"grant_id": grant_id, "status": "ready" if staging else "active"}
            primary = self.cipher.decrypt(claimed["primary_key_cipher"])
            secondary = self.cipher.decrypt(claimed["secondary_key_cipher"])
            if not primary or not secondary:
                raise PolicyCompilationError("User gateway consumer credentials are unavailable")
            arguments: dict[str, Any] = {
                "gateway_profile_id": state.identity.gateway_profile_id, "grant_id": grant_id,
                "signing_key_id": signing["id"], "primary_key": primary, "secondary_key": secondary,
            }
            publisher.ensure_user_gateway_subscription(**arguments)
            self.projection.publish_application_binding(state.identity, source)
            self.projection.publish(state)
            self.projection.verify(state)
            current = self.store.gateway_authorization(grant_id)
            if current is None or self._authorization(current)[0].identity != state.identity:
                raise GatewayBindingError(
                    409, "User gateway authorization changed before activation",
                )
            publisher.activate_user_gateway_subscription(**arguments)
            current = self.store.gateway_authorization(grant_id)
            if current is None or self._authorization(current)[0].identity != state.identity:
                raise GatewayBindingError(
                    409, "User gateway authorization changed during activation",
                )
            if not self.store.complete_gateway_binding(
                grant_id, worker_id, claimed["claimed_grant_revision"],
                claimed["claimed_user_revision"],
            ):
                raise GatewayBindingError(409, "User gateway publication lease was lost")
            return {"grant_id": grant_id, "status": "active"}
        except (RetryablePublicationError, GatewayPublicationUnavailable):
            self.store.defer_gateway_binding(grant_id, worker_id)
            return {"grant_id": grant_id, "status": "pending"}
        except Exception:
            if grant is not None:
                self._revoke(grant)
            self.store.fail_gateway_binding(grant_id, worker_id)
            logger.error("User gateway credential publication is unavailable for %s", grant_id)
            return {"grant_id": grant_id, "status": "failed"}