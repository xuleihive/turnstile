from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import Mock, patch
from uuid import UUID, uuid4
from zipfile import ZipFile

import jwt
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError

from backend.services.auth_service import SessionIdentity
from backend.services.client_user import USER_PLUGIN_VERSION, ClientUserService
from backend.services.client_user_gateway import (
    gateway_verification_key,
    issue_gateway_user_token,
    load_gateway_signer,
)
from backend.services.client_user_store import ClientUserStore
from tests.backend.model_platform.test_application_access import _discovery
from tests.platform.api.test_application_access_api import StubSubscriptionKeyClient
from tests.support.paths import REPOSITORY_ROOT
from turnstile_core.config import Settings
from turnstile_core.domain.budget_counting import BudgetPublicationContracts, ModelCountContract
from turnstile_core.domain.client_gateway import (
    GatewayUserGrantState,
    GatewayUserIdentity,
    gateway_token_audience,
)
from turnstile_core.domain.directory import DirectoryPrincipal
from turnstile_core.domain.gateway_targets import ApimTargetRouteBinding
from turnstile_core.domain.ledger import LedgerProtocolConflict
from turnstile_core.domain.models import EnterpriseEntityCatalog, ModelPrice
from turnstile_core.integrations.apim_control_plane_contract import (
    PolicyCompilationError,
    RetryablePublicationError,
)
from turnstile_core.integrations.atomic_ledger import LedgerCompareFailed
from turnstile_core.persistence.client_gateway_store import GatewayBindingError
from turnstile_core.persistence.in_memory import InMemoryRepository
from turnstile_core.security import CredentialCipher
from turnstile_core.services.application_access import ApplicationAccessService
from turnstile_core.services.client_gateway_authorization import (
    GatewayUserAuthorizationWorker,
    configured_gateway_user_parent,
    gateway_user_authorization,
    gateway_user_program_ready,
    resolve_gateway_user_authorization,
)
from turnstile_core.services.client_gateway_projection import GatewayUserGrantProjection


class PlatformSubscriptionKeys(StubSubscriptionKeyClient):
    def application_subscription_keys(self, apim_subscription_id: str) -> tuple[str, str]:
        self.calls.append(("reveal", apim_subscription_id, None))
        if apim_subscription_id == "turnstile-dashboard":
            return "platform-primary", "platform-secondary"
        return "primary-secret", "secondary-secret"


class DesktopStore:
    def issue_download(self, *args: Any) -> None:
        pass

    def activate(self, grant_id: Any) -> dict[str, Any]:
        return {"id": grant_id, "activated": True}


def gateway_identity() -> GatewayUserIdentity:
    return GatewayUserIdentity(
        user_id=uuid4(), person_id="person-test", user_name="Test Person",
        grant_id=uuid4(), installation_id=uuid4(),
        gateway_profile_id=uuid4(), application_id=uuid4(), subscription_id=uuid4(),
        apim_subscription_id="turnstile-user-70000000000040008000000000000007",
        organization_id="org-test", organization_name="Test Organization",
        department_id="department-test", department_name="Test Department", role="member",
        permission_revision=7, user_revision=2, grant_revision=3,
    )


@pytest.mark.parametrize("mode", ["missing", "inactive", "active", "superseded", "error"])
def test_gateway_revocation_distinguishes_completion_from_newer_active_state(mode: str) -> None:
    identity = gateway_identity()
    now = datetime.now(UTC)
    previous = GatewayUserGrantState(
        identity=identity.model_copy(update={
            "permission_revision": identity.permission_revision + (mode == "superseded"),
        }), active=mode != "inactive", expires_at=now + timedelta(seconds=90),
    )
    projection = object.__new__(GatewayUserGrantProjection)
    with (
        patch.object(projection, "_read", return_value=(
            previous.model_dump(mode="json"), "etag",
        ) if mode != "missing" else None) as read,
        patch.object(projection, "replace_if_match", return_value=True) as write,
    ):
        if mode == "error":
            read.side_effect = RuntimeError("Table unavailable")
            with pytest.raises(RuntimeError, match="Table unavailable"):
                projection.revoke(
                    identity.grant_id, identity.gateway_profile_id,
                    grant_revision=identity.grant_revision, user_revision=identity.user_revision,
                    permission_revision=identity.permission_revision, image_revision=1, now=now,
                )
        else:
            assert projection.revoke(
                identity.grant_id, identity.gateway_profile_id,
                grant_revision=identity.grant_revision, user_revision=identity.user_revision,
                permission_revision=identity.permission_revision, image_revision=1, now=now,
            ) is (mode != "superseded")
        if mode != "active":
            write.assert_not_called()
        else:
            write.assert_called_once()


@pytest.mark.parametrize("mutation", [
    "valid", "revoked", "disabled", "expired", "refresh_expired", "unactivated",
    "binding", "person_missing", "person_disabled", "source_disabled", "department_missing",
])
def test_gateway_authorization_snapshot_is_current_and_has_bounded_freshness(mutation: str) -> None:
    identity = gateway_identity()
    now = datetime.now(UTC)
    grant: dict[str, Any] = {
        **identity.model_dump(), "selection": {
            "application_id": str(identity.application_id),
            "subscription_id": str(uuid4()), "gateway_id": str(identity.gateway_profile_id),
        }, "activated": True, "revoked": False, "enabled": True, "status": "active",
        "expires_at": now + timedelta(days=30), "refresh_expires_at": now + timedelta(days=7),
        "image_revision": 1, "image_expires_at": None,
    }
    grant["source_subscription_id"] = UUID(grant["selection"]["subscription_id"])
    principal = DirectoryPrincipal(
        account_id=identity.user_id, email="person@example.test", role="member",
        permission_revision=identity.permission_revision,
    )
    linked: dict[str, Any] | None = {
        "governance_user_id": identity.person_id, "status": "active",
        "manual_disabled": False, "source_disabled": False,
    }
    catalog = EnterpriseEntityCatalog.model_validate({
        "organizations": [{"id": identity.organization_id, "name": identity.organization_name}],
        "departments": [{"id": identity.department_id, "name": identity.department_name,
                         "parent_id": identity.organization_id}],
        "users": [{"id": identity.person_id, "name": identity.user_name,
                   "parent_id": identity.department_id}], "projects": [], "agents": [],
    })
    if mutation == "revoked":
        grant["revoked"] = True
    elif mutation == "disabled":
        grant["enabled"] = False
    elif mutation in {"expired", "refresh_expired"}:
        grant["expires_at" if mutation == "expired" else "refresh_expires_at"] = now
    elif mutation == "unactivated":
        grant["activated"] = False
    elif mutation == "binding":
        grant["selection"]["application_id"] = str(uuid4())
    elif mutation == "person_missing":
        linked = None
    elif mutation in {"person_disabled", "source_disabled"}:
        assert linked is not None
        linked["manual_disabled" if mutation == "person_disabled" else "source_disabled"] = True
    elif mutation == "department_missing":
        catalog = catalog.model_copy(update={"departments": []})
    if mutation != "valid":
        with pytest.raises(GatewayBindingError):
            gateway_user_authorization(grant, principal, linked, catalog, now=now)
        return
    state = gateway_user_authorization(grant, principal, linked, catalog, now=now)
    assert state.identity == identity
    assert state.active is True
    assert (state.expires_at - now).total_seconds() == 90
    grant["refresh_expires_at"] = now + timedelta(seconds=20)
    assert gateway_user_authorization(
        grant, principal, linked, catalog, now=now,
    ).expires_at == grant["refresh_expires_at"]


@pytest.mark.parametrize("mutation", [
    "valid", "directory", "database", "ledger", "http", "path", "query", "userinfo",
])
def test_gateway_configuration_requires_explicit_directory_ledger_and_trusted_issuer(
    mutation: str,
) -> None:
    values: dict[str, Any] = {
        "client_gateway_enabled": True, "directory_source": "database",
        "database_url": "postgresql:///isolated", "ledger_table_endpoint": "https://ledger.example.com",
        "client_gateway_issuer": "https://platform.example.com",
    }
    if mutation == "directory":
        values["directory_source"] = "legacy"
    elif mutation in {"database", "ledger"}:
        values["database_url" if mutation == "database" else "ledger_table_endpoint"] = None
    elif mutation == "http":
        values["client_gateway_issuer"] = "http://platform.example.com"
    elif mutation == "path":
        values["client_gateway_issuer"] += "/runtime"
    elif mutation == "query":
        values["client_gateway_issuer"] += "?target=other"
    elif mutation == "userinfo":
        values["client_gateway_issuer"] = "https://other@platform.example.com"
    if mutation != "valid":
        with pytest.raises(ValidationError):
            Settings(**values)
        return
    assert Settings(**values).client_gateway_enabled is True


@pytest.mark.parametrize("failure", [
    "none", "pending", "projection", "readback", "changed", "lease",
])
def test_gateway_worker_stages_then_projects_before_activating_its_own_credential(
    failure: str,
) -> None:
    identity = gateway_identity()
    state = GatewayUserGrantState(
        identity=identity, active=True, expires_at=datetime.now(UTC) + timedelta(seconds=90),
    )
    store, projection, publisher = Mock(), Mock(), Mock()
    cipher = CredentialCipher(Fernet.generate_key())
    grant = {
        "grant_id": identity.grant_id,
        "claimed_grant_revision": identity.grant_revision,
        "claimed_user_revision": identity.user_revision,
        "primary_key_cipher": cipher.encrypt("independent-primary"),
        "secondary_key_cipher": cipher.encrypt("independent-secondary"),
    }
    store.claim_gateway_binding.return_value = grant
    store.gateway_authorization.return_value = grant
    store.active_gateway_signing_key.return_value = {"id": uuid4()}
    store.complete_gateway_binding.return_value = failure != "lease"
    events: list[str] = []
    publisher.ensure_user_gateway_subscription.side_effect = lambda **kwargs: events.append("stage")
    publisher.activate_user_gateway_subscription.side_effect = (
        lambda **kwargs: events.append("activate")
    )
    projection.publish_application_binding.side_effect = lambda *args: events.append("mapping")
    projection.publish.side_effect = lambda *args: events.append("grant")
    projection.verify.side_effect = lambda *args: events.append("readback")
    if failure == "pending":
        publisher.ensure_user_gateway_subscription.side_effect = RetryablePublicationError(
            "Not ready",
        )
    elif failure == "projection":
        projection.publish.side_effect = RuntimeError("Table unavailable")
    elif failure == "readback":
        projection.verify.side_effect = RuntimeError("Table readback differs")
    settings = Settings(database_url="postgresql:///isolated")
    worker = GatewayUserAuthorizationWorker(store, Mock(), settings, projection, cipher,
                                            lambda gateway: publisher)
    authorizations = [(state, "original-subscription")] * 3
    if failure == "changed":
        authorizations[1] = (state.model_copy(update={
            "identity": identity.model_copy(update={"user_revision": identity.user_revision + 1}),
        }), "original-subscription")
    with patch.object(worker, "_authorization", side_effect=authorizations), patch.object(
        worker, "_revoke",
    ) as revoke:
        result = worker.run_once("publisher-one")
    assert result is not None
    if failure == "pending":
        assert result["status"] == "pending"
        store.defer_gateway_binding.assert_called_once_with(identity.grant_id, "publisher-one")
        store.fail_gateway_binding.assert_not_called()
        publisher.activate_user_gateway_subscription.assert_not_called()
        projection.publish.assert_not_called()
        revoke.assert_not_called()
        return
    if failure != "none":
        assert result["status"] == "failed"
        store.fail_gateway_binding.assert_called_once_with(identity.grant_id, "publisher-one")
        revoke.assert_called_once()
        if failure != "lease":
            publisher.activate_user_gateway_subscription.assert_not_called()
        return
    assert result["status"] == "active"
    assert events == ["stage", "mapping", "grant", "readback", "activate"]
    arguments = publisher.ensure_user_gateway_subscription.call_args.kwargs
    assert arguments["primary_key"] == "independent-primary"
    assert arguments["secondary_key"] == "independent-secondary"
    store.complete_gateway_binding.assert_called_once_with(
        identity.grant_id, "publisher-one", identity.grant_revision, identity.user_revision,
    )
    revoke.assert_not_called()


@pytest.mark.parametrize("failure", ["mapping", "projection", "verification", "revocation"])
def test_gateway_refresh_propagates_transient_projection_and_revocation_failures(
    failure: str,
) -> None:
    identity = gateway_identity()
    state = GatewayUserGrantState(
        identity=identity, active=True, expires_at=datetime.now(UTC) + timedelta(seconds=90),
    )
    store, projection = Mock(), Mock()
    grant = {"grant_id": identity.grant_id}
    store.gateway_authorization.return_value = grant
    operation = {
        "mapping": projection.publish_application_binding,
        "projection": projection.publish,
        "verification": projection.verify,
    }.get(failure)
    if operation is not None:
        operation.side_effect = RuntimeError("Transient Table failure")
    worker = GatewayUserAuthorizationWorker(
        store, Mock(), Settings(), projection, Mock(), Mock(),
    )
    with patch.object(
        worker, "_authorization", return_value=(state, "original-subscription"),
    ) as authorization, patch.object(
        worker, "_revoke", side_effect=RuntimeError("Transient Table failure"),
    ):
        if failure == "revocation":
            authorization.side_effect = GatewayBindingError(401, "Revoked")
        with pytest.raises(RuntimeError, match="Transient Table failure"):
            worker.refresh_authorizations(grant_id=identity.grant_id)
    store.complete_gateway_revocation.assert_not_called()


@pytest.mark.parametrize("failure", ["none", "projection", "retirement", "stale"])
@pytest.mark.parametrize("superseded", [False, True])
def test_gateway_revocation_confirms_its_window_only_after_table_success(
    failure: str, superseded: bool,
) -> None:
    identity = gateway_identity()
    store, projection, directory = Mock(), Mock(), Mock()
    store.begin_gateway_revocation.return_value = failure != "stale"
    projection.revoke.side_effect = (
        RuntimeError("Transient Table failure") if failure == "projection" else None
    )
    projection.revoke.return_value = not superseded
    directory.principal.return_value.permission_revision = identity.permission_revision
    cipher = CredentialCipher(Fernet.generate_key())
    publisher = Mock()
    if failure == "retirement":
        publisher.retire_user_gateway_subscription.side_effect = RuntimeError(
            "Transient subscription retirement failure",
        )
    grant = {
        "grant_id": identity.grant_id, "gateway_profile_id": identity.gateway_profile_id,
        "user_id": identity.user_id, "email": "unit@example.test", "role": identity.role,
        "grant_revision": identity.grant_revision, "user_revision": identity.user_revision,
        "image_revision": 1, "projection_refresh_revision": 3,
        "primary_key_cipher": cipher.encrypt("user-primary"),
        "secondary_key_cipher": cipher.encrypt("user-secondary"),
    }
    worker = GatewayUserAuthorizationWorker(
        store, Mock(), Settings(database_url="postgresql:///isolated"), projection, cipher,
        lambda target: publisher,
    )
    with patch(
        "turnstile_core.services.client_gateway_authorization.directory_store",
        return_value=directory,
    ):
        if failure == "stale":
            worker._revoke(grant)
            projection.revoke.assert_not_called()
            publisher.retire_user_gateway_subscription.assert_not_called()
            store.complete_gateway_revocation.assert_not_called()
            return
        if failure == "projection" or failure == "retirement" and not superseded:
            with pytest.raises(RuntimeError, match="Transient"):
                worker._revoke(grant)
            store.complete_gateway_revocation.assert_not_called()
            if failure == "projection":
                publisher.retire_user_gateway_subscription.assert_not_called()
        elif superseded:
            worker._revoke(grant)
            store.complete_gateway_revocation.assert_not_called()
            publisher.retire_user_gateway_subscription.assert_not_called()
        else:
            worker._revoke(grant)
            store.complete_gateway_revocation.assert_called_once_with(
                identity.grant_id, identity.grant_revision, identity.user_revision,
                identity.permission_revision, 1, grant["projection_refresh_revision"],
            )
            publisher.retire_user_gateway_subscription.assert_called_once_with(
                grant_id=identity.grant_id, primary_key="user-primary",
                secondary_key="user-secondary",
            )
    projection.revoke.assert_called_once()


@pytest.mark.parametrize("mode", ["disabled", "no_binding", "enabled"])
def test_gateway_canonical_parent_uses_only_the_approved_target_and_public_key(mode: str) -> None:
    from turnstile_core.integrations.apim_budget_execution import compose_budget_execution_parent

    gateway_id = uuid4()
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = gateway_verification_key(private, "unit-user-signer")
    template = (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text()
    source = compose_budget_execution_parent(template, template, enabled=True)
    store = Mock()
    store.gateway_authorizations.return_value = [{
        "gateway_profile_id": uuid4() if mode == "no_binding" else gateway_id,
    }]
    store.active_gateway_signing_key.return_value = {
        "public_key": public, "private_key_cipher": b"private-must-not-appear",
    }
    settings = Settings(
        client_gateway_enabled=mode != "disabled", directory_source="database",
        database_url="postgresql:///isolated", ledger_table_endpoint="https://ledger.example.com",
        client_gateway_issuer="https://platform.example.com",
    )
    with patch(
        "turnstile_core.services.client_gateway_authorization.ClientGatewayStore",
        return_value=store,
    ) as factory:
        result = configured_gateway_user_parent(source, gateway_id, settings)
    if mode != "enabled":
        assert result == source
        if mode == "disabled":
            factory.assert_not_called()
        return
    assert "gatewayUserPolicyVersion" in result
    assert str(gateway_id) in result and public["n"] in result
    assert "private-must-not-appear" not in result
    store.close.assert_called_once()


@pytest.mark.parametrize("mode", [
    "application_owner", "platform_default", "owner", "owner_removed", "owner_demoted",
    "wrong_gateway", "source_disabled", "system_managed",
])
def test_gateway_authorization_preserves_original_application_ownership(mode: str) -> None:
    identity = gateway_identity()
    if mode == "owner":
        identity = identity.model_copy(update={"role": "owner"})
    state = GatewayUserGrantState(
        identity=identity, active=True, expires_at=datetime.now(UTC) + timedelta(seconds=90),
    )
    source_id = uuid4()
    grant = {
        "user_id": identity.user_id, "email": "person@example.test", "role": identity.role,
        "application_id": identity.application_id, "source_subscription_id": source_id,
        "gateway_profile_id": identity.gateway_profile_id,
        "authorization_kind": "owner" if mode in {"owner", "owner_demoted"} else
            "platform_default" if mode == "platform_default" else "application_owner",
    }
    application = {
        "status": "active", "gateway_profile_id": identity.gateway_profile_id,
        "system_managed": mode == "system_managed",
        "owner_id": str(identity.user_id) if mode != "owner_removed" else str(uuid4()),
    }
    source = {
        "id": source_id, "apim_subscription_id": "original-source",
        "gateway_profile_id": uuid4() if mode == "wrong_gateway" else identity.gateway_profile_id,
        "state": "suspended" if mode == "source_disabled" else "active", "scope_exists": True,
    }
    repository = Mock()
    repository.get_gateway_application.return_value = application
    repository.list_gateway_application_subscriptions.return_value = [source]
    repository.registry.return_value = {"runtimes": [], "models": []}
    repository.list_assigned_model_routers.return_value = []
    with (
        patch("turnstile_core.services.client_gateway_authorization.directory_store"),
        patch("turnstile_core.services.client_gateway_authorization.catalog_for"),
        patch("turnstile_core.services.client_gateway_authorization.gateway_user_authorization",
              return_value=state),
    ):
        if mode in {
            "owner_removed", "owner_demoted", "wrong_gateway", "source_disabled", "system_managed",
        }:
            with pytest.raises((GatewayBindingError, PolicyCompilationError)):
                resolve_gateway_user_authorization(
                    grant, repository, Settings(database_url="postgresql:///isolated"),
                )
            return
        assert resolve_gateway_user_authorization(
            grant, repository, Settings(database_url="postgresql:///isolated"),
        ) == (state, "original-source")


@pytest.mark.parametrize("role", ["owner", "member"])
@pytest.mark.parametrize("restriction", ["none", "model", "runtime"])
def test_gateway_authorization_projects_model_and_runtime_role_intersection(
    role: str, restriction: str,
) -> None:
    identity = gateway_identity().model_copy(update={"role": role})
    state = GatewayUserGrantState(
        identity=identity, active=True, expires_at=datetime.now(UTC) + timedelta(seconds=90),
    )
    source_id, runtime_id = uuid4(), uuid4()
    grant = {
        "user_id": identity.user_id, "email": "person@example.test", "role": role,
        "application_id": identity.application_id, "source_subscription_id": source_id,
        "gateway_profile_id": identity.gateway_profile_id, "authorization_kind": "platform_default",
    }
    model = {"runtime_id": runtime_id, "model_key": "role-model",
             "allowed_roles": ["owner"] if restriction == "model" else ["owner", "member"]}
    runtime = {"id": runtime_id, "gateway_profile_id": identity.gateway_profile_id,
               "allowed_roles": ["owner"] if restriction == "runtime" else ["owner", "member"]}
    repository = Mock()
    repository.registry.return_value = {"models": [model], "runtimes": [runtime]}
    repository.list_assigned_model_routers.return_value = []
    repository.get_gateway_application.return_value = {
        "status": "active", "system_managed": False,
        "gateway_profile_id": identity.gateway_profile_id,
    }
    repository.list_gateway_application_subscriptions.return_value = [{
        "id": source_id, "gateway_profile_id": identity.gateway_profile_id,
        "state": "active", "scope_exists": True, "apim_subscription_id": "original-source",
    }]
    with (
        patch("turnstile_core.services.client_gateway_authorization.directory_store"),
        patch("turnstile_core.services.client_gateway_authorization.catalog_for"),
        patch("turnstile_core.services.client_gateway_authorization.gateway_user_authorization",
              return_value=state),
    ):
        projected, source = resolve_gateway_user_authorization(
            grant, repository, Settings(database_url="postgresql:///isolated"),
        )
        assert projected.role_allowed_models == (
            ("role-model",) if role == "owner" or restriction == "none" else ()
        )
        assert source == "original-source"
        model["allowed_roles"] = ["owner"]
        runtime["allowed_roles"] = ["owner"]
        tightened, _ = resolve_gateway_user_authorization(
            grant, repository, Settings(database_url="postgresql:///isolated"),
        )
        assert tightened.role_allowed_models == (("role-model",) if role == "owner" else ())
        assert tightened.identity == projected.identity


@pytest.mark.parametrize("status", [
    "pending", "active", "image", "failed", "foreign_user", "refresh_expiring", "grant_expiring",
    "template",
])
def test_gateway_credentials_are_control_plane_only_and_release_only_an_active_user_key(
    status: str,
) -> None:
    from dataclasses import replace

    service, unused_repository, identity = client_service()
    gateway = gateway_identity()
    identity = replace(identity, id=str(gateway.user_id), role=gateway.role)
    service.settings = service.settings.model_copy(update={
        "client_gateway_enabled": True, "client_gateway_issuer": service.origin,
        "budget_execution_enabled": True,
        "budget_execution_target_ids": [gateway.gateway_profile_id],
        "ledger_table_endpoint": "https://ledger.example.com", "database_url": "postgresql:///isolated",
    })
    store = Mock()
    service.store = store
    primary = service.cipher.encrypt("independent-user-primary")
    store.ensure_gateway_binding.return_value = {
        "status": "active" if status in {
            "foreign_user", "image", "refresh_expiring", "grant_expiring",
        } else status,
        "primary_key_cipher": primary,
    }
    store.gateway_authorization.return_value = {
        "user_id": uuid4() if status == "foreign_user" else gateway.user_id, "role": gateway.role,
        "image_revision": 1,
    }
    selected = {
        "application_id": str(gateway.application_id), "subscription_id": str(uuid4()),
        "gateway_id": str(gateway.gateway_profile_id), "base_url": "https://gateway.example.com/api",
    }
    now = datetime.now(UTC).replace(microsecond=0)
    grant = {
        "id": gateway.grant_id, "selection": selected,
        "access_expires_at": now + timedelta(minutes=15),
        "refresh_expires_at": now + timedelta(
            seconds=30 if status == "refresh_expiring" else 7 * 86400,
        ),
        "expires_at": now + timedelta(
            seconds=30 if status == "grant_expiring" else 30 * 86400,
        ),
        "image_expires_at": now + timedelta(minutes=2),
        "image_revision": 1,
    }
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    state = GatewayUserGrantState(identity=gateway, active=True, image_revision=1,
                                 expires_at=datetime.now(UTC) + timedelta(seconds=90))
    projection = Mock()
    projection.__enter__ = Mock(return_value=projection)
    projection.__exit__ = Mock(return_value=False)
    with (
        patch.object(service, "selected", return_value=selected),
        patch.object(service, "platform_subscription", return_value=selected),
        patch("backend.services.client_user.gateway_user_program_ready",
              return_value=status != "template"),
          patch("backend.services.client_user.load_gateway_signer",
              return_value=(private, "unit", {})),
        patch("backend.services.client_user.resolve_gateway_user_authorization",
              return_value=(state, "original-subscription")),
        patch("backend.services.client_user.GatewayUserGrantProjection", return_value=projection),
    ):
        if status in {"failed", "foreign_user", "template"}:
            with pytest.raises(HTTPException):
                service.gateway_credentials(grant, identity)
            projection.publish.assert_not_called()
            if status == "template":
                store.ensure_gateway_binding.assert_not_called()
            return
        result = service.gateway_credentials(grant, identity, image=status == "image")
    if status == "pending":
        assert result == {"status": "pending", "retry_after": 20}
        projection.publish.assert_not_called()
        return
    assert result["gateway_url"] == selected["base_url"]
    assert result["subscription_key"] == "independent-user-primary"
    assert "platform-primary" not in result.values()
    claims = jwt.decode(
        result["access_token"], private.public_key(), algorithms=["RS256"],
        audience=gateway_token_audience(gateway.gateway_profile_id), issuer=service.origin,
    )
    assert claims["person_id"] == gateway.person_id
    assert claims["grant_id"] == str(grant["id"])
    assert claims["scp"] == ("Model.Invoke.Images" if status == "image" else "Model.Invoke")
    if status == "image":
        assert claims["image_revision"] == 1
        image_expiry = grant["image_expires_at"]
        assert isinstance(image_expiry, datetime)
        assert claims["exp"] == int(image_expiry.timestamp())
    elif status in {"refresh_expiring", "grant_expiring"}:
        boundary = grant["refresh_expires_at" if status == "refresh_expiring" else "expires_at"]
        assert isinstance(boundary, datetime)
        assert claims["exp"] == int(boundary.timestamp())
    else:
        assert claims["exp"] - claims["iat"] == 3600
    projection.verify.assert_called_once_with(state)


@pytest.mark.parametrize("image", [False, True])
def test_jwt_only_credentials_keep_the_existing_identity_and_never_release_a_key(
    image: bool,
) -> None:
    service, _, account = client_service()
    gateway = gateway_identity()
    account = replace(account, id=str(gateway.user_id), role=gateway.role)
    service.settings = service.settings.model_copy(update={
        "client_gateway_enabled": True, "client_gateway_jwt_only_enabled": True,
        "client_gateway_issuer": service.origin, "budget_execution_enabled": True,
        "budget_execution_target_ids": [gateway.gateway_profile_id],
        "ledger_table_endpoint": "https://ledger.example.com", "database_url": "postgresql:///unit",
    })
    installation = Mock()
    installation.gateway_endpoint = "https://gateway.example.com/api"
    installation.program.program_sha256 = "a" * 64
    installation.router_enabled = False
    signing_id = uuid4()
    service.store = Mock()
    service.store.ensure_gateway_binding.return_value = {
        "status": "active",
        "jwt_gateway_url": installation.gateway_endpoint + "-users-" + "b" * 24,
        "jwt_program_digest": "b" * 64, "jwt_source_program_digest": "a" * 64,
        "jwt_signing_key_id": signing_id,
        "primary_key_cipher": None, "secondary_key_cipher": None,
    }
    service.store.gateway_authorization.return_value = {
        "user_id": gateway.user_id, "role": gateway.role, "image_revision": 1,
        "installation_generation": 2,
    }
    selected = {
        "application_id": str(gateway.application_id), "subscription_id": str(uuid4()),
        "gateway_id": str(gateway.gateway_profile_id), "base_url": installation.gateway_endpoint,
    }
    now = datetime.now(UTC)
    grant = {
        "id": gateway.grant_id, "credential_version": 2, "selection": selected,
        "expires_at": now + timedelta(days=30), "refresh_expires_at": now + timedelta(days=7),
        "image_expires_at": now + timedelta(seconds=60), "image_revision": 1,
    }
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    state = GatewayUserGrantState(
        identity=gateway, active=True, expires_at=now + timedelta(seconds=60), image_revision=1,
    )
    projection = Mock()
    projection.__enter__ = Mock(return_value=projection)
    projection.__exit__ = Mock(return_value=False)
    with (
        patch.object(service, "selected", return_value=selected),
        patch.object(service, "platform_subscription", return_value=selected),
        patch("backend.services.client_user.gateway_user_program_ready", return_value=True),
        patch("backend.services.client_user.gateway_user_installation", return_value=installation),
        patch("backend.services.client_user.load_gateway_signer",
              return_value=(private, str(signing_id), {})),
        patch("backend.services.client_user.resolve_gateway_user_authorization",
              return_value=(state, "original-source")),
        patch("backend.services.client_user.GatewayUserGrantProjection", return_value=projection),
        patch.object(service.cipher, "decrypt") as decrypt,
    ):
        result = service.gateway_credentials(grant, account, image=image, jwt_only=True)
        decrypt.assert_not_called()
    service.store.ensure_gateway_binding.assert_called_once_with(
        grant["id"], None, None, authorization_kind="platform_default", credential_version=2,
    )
    assert "subscription_key" not in result and result["credential_version"] == 2
    assert result["generation"] == 2
    assert result["gateway_url"] == (
        service.store.ensure_gateway_binding.return_value["jwt_gateway_url"]
    )
    claims = jwt.decode(
        result["access_token"], private.public_key(), algorithms=["RS256"],
        audience=gateway_token_audience(
            gateway.gateway_profile_id, jwt_only=True, gateway_url=result["gateway_url"],
        ),
        issuer=service.origin,
    )
    assert claims["person_id"] == gateway.person_id
    assert claims["application_id"] == str(gateway.application_id)
    assert claims["credential_version"] == "2"
    if image:
        image_expiry = grant["image_expires_at"]
        assert isinstance(image_expiry, datetime)
        assert claims["exp"] == int(image_expiry.timestamp())
    else:
        assert claims["exp"] - claims["iat"] == 900
    assert claims["scp"] == ("Model.Invoke.Images" if image else "Model.Invoke")
    projection.publish_application_binding.assert_called_once_with(gateway, "original-source")
    with pytest.raises(HTTPException, match="credential contract"):
        service.gateway_credentials(grant, account)


def test_jwt_only_download_has_configuration_but_no_bootstrap_credentials_or_grant() -> None:
    service, _, account = client_service()
    service.settings = service.settings.model_copy(update={
        "client_gateway_enabled": True, "client_gateway_jwt_only_enabled": True,
    })
    service.store = Mock()
    installation = Mock(gateway_endpoint="https://gateway.example.com/api")
    installation.program.scope.gateway_id = "managed"
    with patch("backend.services.client_user.gateway_user_installation", return_value=installation):
        archive = service.package(account)
    service.store.issue_download.assert_not_called()
    service.store.activate.assert_not_called()
    with ZipFile(BytesIO(archive)) as package:
        prefix = service.package_filename(account).removesuffix(".zip") + "/"
        config = json.loads(package.read(prefix + "aigateway-user.config.json"))
        assert config["version"] == 6 and "authorization" not in config
        assert config["selection"]["gateway_url"] == installation.gateway_endpoint
        service.store.gateway_binding.assert_not_called()
        for name in package.namelist():
            if name.endswith((".json", ".mjs")):
                assert b'"access_token":' not in package.read(name)
                assert b'"refresh_token":' not in package.read(name)
        assert prefix + "secure-auth.mjs" in package.namelist()


def test_user_gateway_requires_an_active_registered_fixed_program() -> None:
    from tests.backend.model_platform.test_apim_onboarding import (
        onboarding_configuration,
        onboarding_plan,
    )
    from turnstile_core.domain.gateway_targets import CapabilitySupport
    from turnstile_core.integrations.apim_onboarding_policy import render_onboarding_fixed_program

    plan = onboarding_plan()
    program = render_onboarding_fixed_program(
        plan.request, onboarding_configuration(),
        (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
        self_hosted_gateway=CapabilitySupport.UNSUPPORTED,
    )
    repository = Mock()
    repository.get_gateway_profiles.return_value = [{
        "id": plan.request.gateway_profile_id, "enabled": True, "implementation": "apim",
        "config": {},
    }]
    publication = {"id": uuid4(), "status": "active", "resource_manifest": {}}
    repository.effective_gateway_publication.return_value = publication
    assert not gateway_user_program_ready(repository, plan.request.gateway_profile_id)
    publication["resource_manifest"] = {
        "fixed_route_program": program.installation(
            "a" * 64, "https://gateway.example.com/api",
        ).model_dump(mode="json"),
    }
    assert gateway_user_program_ready(repository, plan.request.gateway_profile_id)
    publication["status"] = "queued"
    assert not gateway_user_program_ready(repository, plan.request.gateway_profile_id)


@pytest.mark.parametrize("binding", ["missing", "foreign", "legacy"])
def test_active_jwt_catalog_requires_its_prepared_program_endpoint(binding: str) -> None:
    service, _, identity = client_service()
    selected = service.default_subscription(identity)
    service.settings.client_gateway_enabled = True
    service.settings.client_gateway_jwt_only_enabled = True
    service.store = Mock()
    service.store.gateway_binding.return_value = None if binding == "missing" else {
        "status": "active", "jwt_gateway_url": (
            "https://foreign.example.com/api-users-" + "b" * 24
            if binding == "foreign" else selected["base_url"] + "-users"
        ),
    }
    installation = Mock(gateway_endpoint=selected["base_url"])
    installation.program.scope.gateway_id = "managed"
    with (
        patch("backend.services.client_user.gateway_user_installation", return_value=installation),
        pytest.raises(HTTPException, match="Prepare and verify"),
    ):
        service.catalog({
            "id": uuid4(), "selection": selected, "activated": True, "credential_version": 2,
        }, identity)
    service.store.activate.assert_not_called()


def test_gateway_user_token_binds_identity_without_a_per_request_model_or_key() -> None:
    identity = gateway_identity()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC).replace(microsecond=0)
    issued = issue_gateway_user_token(
        private_key, "test-key", "https://platform.example.com", identity,
        now=now, session_expires_at=now + timedelta(hours=1),
    )
    public = gateway_verification_key(private_key, "test-key")
    assert set(public) == {"kty", "n", "e", "kid", "use", "alg"}
    assert public["kty"] == "RSA" and public["alg"] == "RS256"
    claims = jwt.decode(
        issued.access_token.get_secret_value(), jwt.PyJWK.from_dict(public).key,
        algorithms=["RS256"], audience=gateway_token_audience(identity.gateway_profile_id),
        issuer="https://platform.example.com",
        options={"require": ["exp", "iat", "sub", "sid", "jti"]},
    )
    assert claims["sub"] == str(identity.user_id)
    assert claims["sid"] == str(identity.grant_id)
    assert claims["tid"] == str(identity.gateway_profile_id)
    assert claims["oid"] == str(identity.user_id)
    assert claims["person_id"] == "person-test"
    assert claims["permission_revision"] == 7
    assert claims["user_revision"] == 2
    assert claims["grant_revision"] == 3
    assert claims["application_id"] == str(identity.application_id)
    assert claims["subscription_id"] == str(identity.subscription_id)
    assert claims["apim_subscription_id"] == "turnstile-user-70000000000040008000000000000007"
    assert claims["scp"] == "Model.Invoke"
    assert claims["exp"] - claims["iat"] == 3600
    assert "model" not in claims and "request_id" not in claims
    assert "subscription_key" not in claims
    assert issued.access_token.get_secret_value() not in repr(issued)


def test_jwt_only_token_cannot_be_replayed_on_another_program_endpoint() -> None:
    identity = gateway_identity()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    endpoint = "https://gateway.example.com/api-users-" + "a" * 24
    other_endpoint = "https://gateway.example.com/api-users-" + "b" * 24
    issued = issue_gateway_user_token(
        private_key, "test-key", "https://platform.example.com", identity,
        now=now, session_expires_at=now + timedelta(hours=1),
        jwt_only=True, gateway_url=endpoint,
    )
    token = issued.access_token.get_secret_value()
    claims = jwt.decode(
        token, private_key.public_key(),
        audience=gateway_token_audience(
            identity.gateway_profile_id, jwt_only=True, gateway_url=endpoint,
        ), algorithms=["RS256"], issuer="https://platform.example.com",
    )
    assert claims["credential_version"] == "2"
    assert claims["exp"] - claims["iat"] == 900
    with pytest.raises(jwt.InvalidAudienceError):
        jwt.decode(
            token, private_key.public_key(),
            audience=gateway_token_audience(
                identity.gateway_profile_id, jwt_only=True, gateway_url=other_endpoint,
            ), algorithms=["RS256"], issuer="https://platform.example.com",
        )
    with pytest.raises(ValueError, match="prepared gateway endpoint"):
        issue_gateway_user_token(
            private_key, "test-key", "https://platform.example.com", identity,
            now=now, session_expires_at=now + timedelta(hours=1), jwt_only=True,
        )


@pytest.mark.parametrize("denial", ["gateway", "issuer", "signature", "algorithm"])
def test_gateway_user_token_rejects_cross_boundary_and_forged_credentials(denial: str) -> None:
    identity = gateway_identity()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC)
    issued = issue_gateway_user_token(
        private_key, "test-key", "https://platform.example.com", identity,
        now=now, session_expires_at=now + timedelta(minutes=10),
    )
    token = issued.access_token.get_secret_value()
    public_key = private_key.public_key()
    audience = gateway_token_audience(identity.gateway_profile_id)
    issuer = "https://platform.example.com"
    error: type[jwt.InvalidTokenError]
    if denial == "gateway":
        audience = gateway_token_audience(uuid4())
        error = jwt.InvalidAudienceError
    elif denial == "issuer":
        issuer = "https://other.example.com"
        error = jwt.InvalidIssuerError
    elif denial == "signature":
        public_key = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
        error = jwt.InvalidSignatureError
    else:
        claims = jwt.decode(token, options={"verify_signature": False})
        public_der = public_key.public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        token = jwt.encode(claims, public_der, algorithm="HS256")
        error = jwt.InvalidAlgorithmError
    with pytest.raises(error):
        jwt.decode(token, public_key, algorithms=["RS256"], audience=audience, issuer=issuer)


def test_gateway_user_token_cannot_outlive_the_authorizing_session() -> None:
    identity = gateway_identity()
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(UTC).replace(microsecond=0)
    expiry = now + timedelta(seconds=30)
    issued = issue_gateway_user_token(
        private_key, "test-key", "https://platform.example.com", identity,
        now=now, session_expires_at=expiry,
    )
    assert issued.expires_at == expiry
    claims = jwt.decode(issued.access_token.get_secret_value(), options={"verify_signature": False})
    assert claims["exp"] == int(expiry.timestamp())
    with pytest.raises(ValueError, match="expired session"):
        issue_gateway_user_token(
            private_key, "test-key", "https://platform.example.com", identity,
            now=now, session_expires_at=now,
        )


@pytest.mark.parametrize("mutation", [
    "permission_revision", "user_revision", "grant_revision", "revival", "stale_heartbeat",
])
def test_gateway_grant_projection_never_rolls_back_or_revives(mutation: str) -> None:
    identity = gateway_identity()
    expiry = datetime.now(UTC) + timedelta(minutes=5)
    previous = GatewayUserGrantState(identity=identity, active=False, expires_at=expiry)
    incoming_identity = identity
    if mutation.endswith("revision"):
        incoming_identity = identity.model_copy(update={mutation: getattr(identity, mutation) - 1})
    incoming = GatewayUserGrantState(
        identity=incoming_identity, active=mutation == "revival",
        expires_at=expiry - timedelta(seconds=1) if mutation == "stale_heartbeat" else expiry,
    )
    store = GatewayUserGrantProjection("https://ledger.example.com", "Ledger")
    try:
        with (
            patch.object(store, "_read", return_value=(previous.model_dump(mode="json"), "etag")),
            patch.object(store, "replace_if_match") as write,
        ):
            assert store.publish(incoming) is False
            write.assert_not_called()
    finally:
        store.close()


def test_gateway_role_projection_refresh_cannot_restore_an_older_model_permission() -> None:
    identity = gateway_identity()
    now = datetime.now(UTC)
    previous = GatewayUserGrantState(
        identity=identity, active=True, expires_at=now + timedelta(seconds=80),
        role_allowed_models=("shared-model", "owner-only-model"),
    )
    current = previous.model_copy(update={
        "expires_at": now + timedelta(seconds=90), "role_allowed_models": ("shared-model",),
    })
    projection = object.__new__(GatewayUserGrantProjection)
    with (
        patch.object(projection, "_read", return_value=(
            previous.model_dump(mode="json"), '\"old\"',
        )) as read,
        patch.object(projection, "replace_if_match", return_value=True) as write,
    ):
        assert projection.publish(current)
        written = write.call_args.args[2]
        assert json.loads(written["Document"])["role_allowed_models"] == ["shared-model"]
        read.return_value = (current.model_dump(mode="json"), '\"current\"')
        assert not projection.publish(previous)
        projection.verify(current)
        with pytest.raises(LedgerProtocolConflict):
            projection.publish(current.model_copy(update={
                "identity": identity.model_copy(update={"person_id": "forged-person"}),
            }))
        read.return_value = (previous.model_copy(update={
            "expires_at": current.expires_at,
        }).model_dump(mode="json"), '\"wrong-models\"')
        with pytest.raises(LedgerCompareFailed, match="readback differs"):
            projection.verify(current)


def test_gateway_grant_projection_requires_compare_and_swap_for_state_changes() -> None:
    identity = gateway_identity()
    expiry = datetime.now(UTC) + timedelta(minutes=5)
    previous = GatewayUserGrantState(identity=identity, active=True, expires_at=expiry)
    revoked = GatewayUserGrantState(
        identity=identity.model_copy(update={"grant_revision": identity.grant_revision + 1}),
        active=False, expires_at=expiry,
    )
    store = GatewayUserGrantProjection("https://ledger.example.com", "Ledger")
    try:
        with (
            patch.object(store, "_read", return_value=(previous.model_dump(mode="json"), "etag")),
            patch.object(store, "replace_if_match", return_value=True) as write,
        ):
            assert store.publish(revoked) is True
            write.assert_called_once_with(
                f"client-user|{identity.gateway_profile_id}", f"G|{identity.grant_id}",
                {"Document": revoked.model_dump_json()}, "etag",
            )
    finally:
        store.close()


def test_stale_image_projection_cannot_restore_a_revoked_image_capability() -> None:
    identity = gateway_identity()
    expiry = datetime.now(UTC) + timedelta(seconds=90)
    previous = GatewayUserGrantState(
        identity=identity, active=True, expires_at=expiry,
        image_revision=3, image_expires_at=None,
    )
    stale = previous.model_copy(update={
        "image_revision": 2, "image_expires_at": expiry,
        "expires_at": expiry + timedelta(seconds=20),
    })
    store = GatewayUserGrantProjection("https://ledger.example.com", "Ledger")
    try:
        with (
            patch.object(store, "_read", return_value=(previous.model_dump(mode="json"), "etag")),
            patch.object(store, "replace_if_match") as write,
        ):
            assert store.publish(stale) is False
            write.assert_not_called()
    finally:
        store.close()


@pytest.mark.parametrize("mutation", [
    "valid", "unchanged", "updated", "application", "disabled", "scope",
])
def test_gateway_application_binding_preserves_the_original_application_budget(
    mutation: str,
) -> None:
    identity = gateway_identity()
    source = {
        "ApplicationId": str(identity.application_id), "ApplicationSlug": "original",
        "ApplicationName": "Original Application", "ApplicationType": "service",
        "ApplicationStatus": "active", "OrganizationId": "application-org",
        "OrganizationName": "Application Organization", "DepartmentId": "application-dept",
        "DepartmentName": "Application Department", "SubscriptionState": "active",
        "ScopeExists": True,
    }
    if mutation == "application":
        source["ApplicationId"] = str(uuid4())
    elif mutation == "disabled":
        source["ApplicationStatus"] = "retired"
    elif mutation == "scope":
        source["ScopeExists"] = False
    current = (dict(source), '"binding-etag"') if mutation in {"unchanged", "updated"} else None
    if mutation == "updated":
        assert current is not None
        current[0]["ApplicationName"] = "Previous Application Name"
    store = GatewayUserGrantProjection("https://ledger.example.com", "Ledger")
    try:
        with (
            patch.object(store, "read_entity", return_value=source) as read,
            patch.object(store, "read_versioned_entity", return_value=current),
            patch.object(store, "replace_if_match", return_value=True) as write,
        ):
            if mutation in {"application", "disabled", "scope"}:
                with pytest.raises(LedgerProtocolConflict):
                    store.publish_application_binding(identity, "original-subscription")
                write.assert_not_called()
                return
            store.publish_application_binding(identity, "original-subscription")
            if mutation == "unchanged":
                write.assert_not_called()
                read.assert_called_once_with(
                    f"app-map|{identity.gateway_profile_id}", "original-subscription",
                )
                return
            write.assert_called_once_with(
                f"app-map|{identity.gateway_profile_id}", identity.apim_subscription_id,
                source, current[1] if current is not None else None,
            )
    finally:
        store.close()


def test_gateway_signer_persists_encrypted_material_and_reuses_the_committed_key() -> None:
    store = Mock()
    cipher = CredentialCipher(Fernet.generate_key())
    retained: dict[str, Any] = {}

    def save(key_id: UUID, encrypted: bytes, public: dict[str, Any]) -> dict[str, Any]:
        retained.update(id=key_id, private_key_cipher=encrypted, public_key=public)
        return retained

    store.active_gateway_signing_key.side_effect = lambda: dict(retained) if retained else None
    store.gateway_signing_key.side_effect = save
    first, key_id, public = load_gateway_signer(store, cipher)
    second, repeated_id, repeated_public = load_gateway_signer(store, cipher)
    assert first.key_size == 3072 and second.key_size == 3072
    assert first.public_key().public_numbers() == second.public_key().public_numbers()
    assert key_id == repeated_id and public == repeated_public
    assert store.gateway_signing_key.call_count == 1
    assert "d" not in public and "private_key_cipher" not in public


def test_gateway_signer_refuses_a_private_and_public_key_mismatch() -> None:
    store = Mock()
    cipher = CredentialCipher(Fernet.generate_key())
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encoded = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    store.active_gateway_signing_key.return_value = {
        "id": uuid4(), "private_key_cipher": cipher.encrypt(encoded), "public_key": {},
    }
    with pytest.raises(ValueError, match="does not match"):
        load_gateway_signer(store, cipher)
    store.gateway_signing_key.assert_not_called()


def client_service() -> tuple[ClientUserService, InMemoryRepository, SessionIdentity]:
    repository = InMemoryRepository()
    gateway = repository.gateways[0]
    gateway["base_url"] = "https://gateway.example.com/turnstile/llm"
    pub = uuid4()
    repository.effective_gateway_releases[gateway["id"]] = pub
    repository.gateway_publications.append(
        {
            "id": pub,
            "desired_spec": {
                "bindings": [],
                "discovery_models": [{"id": m["model_key"]} for m in repository.models],
            },
        }
    )
    applications = ApplicationAccessService(
        repository,
        sync_available=True,
        key_management_available=True,
        key_client=PlatformSubscriptionKeys(),
    )
    applications.sync_discovery(_discovery("cc-switch", "turnstile-dashboard", "master"), "test")
    settings = Settings(
        apim_gateway_url=str(gateway["base_url"]),
        apim_dashboard_subscription_key=SecretStr("platform-primary"),
        credential_encryption_key=SecretStr(Fernet.generate_key().decode()),
    )
    service = ClientUserService(
        cast(ClientUserStore, DesktopStore()),
        repository,
        applications,
        settings,
        enabled=True,
        origin="https://platform.example.com",
    )
    identity = SessionIdentity(
        id=str(uuid4()),
        email="test@example.com",
        name="Test",
        role="owner",
        method="password",
        session_expires_at=datetime.now(UTC),
    )
    repository.upsert_token_budget(
        datetime.now(UTC).date().replace(day=1), "user", identity.effective_user_id,
        None, 1_000_000, 80, "fixture",
    )
    return service, repository, identity


@pytest.mark.parametrize("access", [
    "assigned", "revoked", "creator_revoked", "disabled", "role_denied", "application_denied",
    "unpublished_candidate", "legacy_program", "foreign_gateway",
])
@pytest.mark.parametrize("jwt_only", [False, True])
def test_personal_catalog_and_gateway_grant_agree_on_native_router_access(
    access: str, jwt_only: bool,
) -> None:
    from tests.platform.api.test_model_router_api import valid_definition

    service, repo, identity = client_service()
    identity = replace(
        identity, role="member",
        governance_user_id=identity.email if access == "creator_revoked" else "router-assignee",
    )
    selected = service.default_subscription(identity)
    model_id = UUID(selected["models"][0]["model_id"])
    owner_id = UUID(identity.id) if access == "creator_revoked" else uuid4()
    creator = identity.email if access == "creator_revoked" else "router-owner@example.test"
    router = repo.create_model_router(owner_id, creator, {
        "name": "Assigned personal router", "description": "",
        "definition": valid_definition(model_id), "updated_by": "router-owner@example.test",
    })
    assert router is not None
    router_id = UUID(str(router["id"]))
    assert repo.publish_model_router(router_id, owner_id, "router-owner@example.test")
    assert repo.set_model_router_assignment(
        router_id, identity.effective_user_id, True, "fixture",
    )
    repo.user_model_policies[identity.effective_user_id] = {
        "user_id": identity.effective_user_id, "model_ids": [],
    }
    publication = repo.gateway_publications[0]
    publication["resource_manifest"] = {"fixed_route_program": {
        "router_enabled": True, "personal_router_enabled": access != "legacy_program",
        "program": {"scope": {"target_id": selected["gateway_id"]}},
    }}
    if access in {"revoked", "creator_revoked"}:
        repo.set_model_router_assignment(router_id, identity.effective_user_id, False, "fixture")
    elif access == "disabled":
        repo.disable_model_router(router_id, owner_id, "fixture")
    elif access == "role_denied":
        next(m for m in repo.models if m["id"] == model_id)["allowed_roles"] = ["owner"]
    elif access == "application_denied":
        repo.update_gateway_application_model_access(
            UUID(selected["application_id"]), "restricted", [], "fixture",
        )
    elif access == "unpublished_candidate":
        publication["desired_spec"]["discovery_models"] = []
    elif access == "foreign_gateway":
        publication["resource_manifest"]["fixed_route_program"]["program"]["scope"] = {
            "target_id": str(uuid4()),
        }
    service.settings.client_gateway_enabled = True
    service.settings.client_gateway_jwt_only_enabled = jwt_only
    installation = Mock()
    installation.router_enabled = True
    installation.gateway_endpoint = selected["base_url"]
    installation.program.scope.gateway_id = "managed"
    installation.program.program_sha256 = "a" * 64
    bound_endpoint = selected["base_url"] + "-users-" + "b" * 24
    with (
        patch("backend.services.client_user.gateway_user_installation", return_value=(
            None if access == "foreign_gateway" else installation
        )),
        patch.object(service.store, "gateway_binding", create=True, return_value={
            "status": "active", "jwt_gateway_url": bound_endpoint,
        }),
    ):
        if jwt_only and access == "foreign_gateway":
            with pytest.raises(HTTPException):
                service.catalog({
                    "id": uuid4(), "selection": selected, "credential_version": 2,
                    "activated": True,
                }, identity, fresh=True)
            return
        data = service.catalog({
            "id": uuid4(), "selection": selected, "activated": True,
            "credential_version": 2 if jwt_only else 1,
        }, identity, fresh=True)
    allowed = access == "assigned" or (jwt_only and access == "legacy_program")
    if allowed:
        assert set(data["models"]) == {str(router_id)}
        exported = data["models"][str(router_id)]
        assert exported["name"] == router["name"]
        assert exported["provider"]["api"] == (bound_endpoint if jwt_only else selected["base_url"])
        assert exported["provider"]["npm"] == "@ai-sdk/openai-compatible"
        assert exported["cost"] is None
        assert exported["limit"]["context"] > 0
        assert data["aliases"][str(router_id)] == str(router_id)
    else:
        assert data["models"] == {}
    gateway = gateway_identity().model_copy(update={
        "user_id": UUID(identity.id), "person_id": identity.effective_user_id,
        "application_id": UUID(selected["application_id"]),
        "gateway_profile_id": UUID(selected["gateway_id"]),
    })
    state = GatewayUserGrantState(
        identity=gateway, active=True, expires_at=datetime.now(UTC) + timedelta(seconds=90),
    )
    with (
        patch("turnstile_core.services.client_gateway_authorization.directory_store"),
        patch("turnstile_core.services.client_gateway_authorization.catalog_for"),
        patch("turnstile_core.services.client_gateway_authorization.gateway_user_authorization",
              return_value=state),
        patch("turnstile_core.services.client_gateway_authorization.gateway_user_installation",
              return_value=installation),
    ):
        projected, _ = resolve_gateway_user_authorization({
            "user_id": gateway.user_id, "email": identity.email, "role": identity.role,
            "application_id": gateway.application_id,
            "source_subscription_id": UUID(selected["subscription_id"]),
            "gateway_profile_id": gateway.gateway_profile_id,
            "credential_version": 2 if jwt_only else 1, "jwt_router_enabled": jwt_only,
            "jwt_source_program_digest": "a" * 64,
            "authorization_kind": "platform_default",
        }, repo, Settings(database_url="postgresql:///isolated"))
    assert (str(router_id) in projected.role_allowed_models) is allowed
    assert projected.router_allowed_models == ((str(router_id),) if allowed else ())


def test_personal_router_name_collision_preserves_the_physical_catalog_entry() -> None:
    from tests.platform.api.test_model_router_api import valid_definition

    service, repo, identity = client_service()
    service.settings.client_gateway_enabled = True
    selected = service.default_subscription(identity)
    grant = {"id": uuid4(), "selection": selected}
    before = service.catalog(grant, identity, fresh=True)
    model = selected["models"][0]
    router = repo.create_model_router(UUID(identity.id), identity.effective_user_id, {
        "name": model["id"], "description": "", "definition": valid_definition(
            UUID(model["model_id"]),
        ), "updated_by": identity.effective_user_id,
    })
    assert router is not None
    assert repo.publish_model_router(
        UUID(str(router["id"])), UUID(identity.id), identity.effective_user_id,
    )
    assert repo.set_model_router_assignment(
        UUID(str(router["id"])), identity.effective_user_id, True, "fixture",
    )
    repo.gateway_publications[0]["resource_manifest"] = {"fixed_route_program": {
        "router_enabled": True, "personal_router_enabled": True,
        "program": {"scope": {"target_id": selected["gateway_id"]}},
    }}
    after = service.catalog(grant, identity, fresh=True)
    router_key = str(router["id"])
    assert after["models"].pop(router_key)["name"] == model["id"]
    assert after["aliases"].pop(router_key) == router_key
    assert after["models"] == before["models"]
    assert after["aliases"] == before["aliases"]


@pytest.mark.parametrize("state", ["registered", "pending", "tampered"])
def test_personal_catalog_and_grant_use_verified_upgrade_without_mutating_the_release(
    state: str,
) -> None:
    from tests.platform.api.test_model_router_api import valid_definition
    from turnstile_core.domain.storage_routes import (
        FixedProgramInstallation,
        FixedProgramUpgrade,
        ProgramIdentity,
        RouteScope,
        document_digest,
    )

    service, repo, identity = client_service()
    selected = service.default_subscription(identity)
    model_id = UUID(selected["models"][0]["model_id"])
    router = repo.create_model_router(UUID(identity.id), identity.effective_user_id, {
        "name": "Upgraded program router", "description": "",
        "definition": valid_definition(model_id),
        "updated_by": identity.effective_user_id,
    })
    assert router is not None
    assert repo.publish_model_router(
        UUID(str(router["id"])), UUID(identity.id), identity.effective_user_id,
    )
    assert repo.set_model_router_assignment(
        UUID(str(router["id"])), identity.effective_user_id, True, "fixture",
    )
    original = FixedProgramInstallation(
        program=ProgramIdentity(
            scope=RouteScope(
                target_id=selected["gateway_id"], api_id="unit-api", gateway_id="managed",
            ), api_revision="1", instance_id="managed",
            program_sha256="a" * 64, trust_binding_sha256="b" * 64,
        ),
        target_identity_sha256="c" * 64, storage_endpoint="https://unitstore.table.core.windows.net",
        storage_table="Routes", gateway_endpoint="https://gateway.example.com/turnstile/llm",
        publisher_subscription_id="unit-probe", parent_policy_sha256="d" * 64,
        operation_policies_sha256={"models": "e" * 64},
        operation_contracts={"models": ("GET", "/v1/models")},
        supported_profiles=("openai-v1",), router_enabled=True,
    )
    publication = repo.gateway_publications[0]
    publication["resource_manifest"] = {"fixed_route_program": original.model_dump(mode="json")}
    upgrade = FixedProgramUpgrade(
        previous_publication_id=str(publication["id"]),
        previous_installation_sha256=document_digest(original),
        installation=original.model_copy(update={
            "program": original.program.model_copy(update={"program_sha256": "f" * 64}),
            "parent_policy_sha256": "1" * 64, "personal_router_enabled": True,
            "model_additions_enabled": True, "legacy_program_sha256": "a" * 64,
        }),
    )
    upgrade.require_previous(str(publication["id"]), original)
    config = repo.gateways[0]["config"]
    if state == "pending":
        config["budget_delegation_cutover"] = {"candidate": upgrade.model_dump(mode="json")}
    else:
        config["fixed_route_program_upgrade"] = upgrade.model_dump(mode="json")
        if state == "tampered":
            config["fixed_route_program_upgrade"]["previous_installation_sha256"] = "0" * 64
    service.settings.client_gateway_enabled = True
    if state == "tampered":
        with pytest.raises(ValueError, match="MODEL_PROGRAM_UPGRADE_BINDING_CHANGED"):
            service.catalog({"id": uuid4(), "selection": selected}, identity, fresh=True)
    else:
        data = service.catalog({"id": uuid4(), "selection": selected}, identity, fresh=True)
        assert (str(router["id"]) in data["models"]) is (state == "registered")
    gateway = gateway_identity().model_copy(update={
        "user_id": UUID(identity.id), "person_id": identity.effective_user_id,
        "application_id": UUID(selected["application_id"]),
        "gateway_profile_id": UUID(selected["gateway_id"]),
    })
    authorization = GatewayUserGrantState(
        identity=gateway, active=True, expires_at=datetime.now(UTC) + timedelta(seconds=90),
    )
    grant = {
        "user_id": gateway.user_id, "email": identity.email, "role": identity.role,
        "application_id": gateway.application_id,
        "source_subscription_id": UUID(selected["subscription_id"]),
        "gateway_profile_id": gateway.gateway_profile_id,
        "authorization_kind": "platform_default",
    }
    with (
        patch("turnstile_core.services.client_gateway_authorization.directory_store"),
        patch("turnstile_core.services.client_gateway_authorization.catalog_for"),
        patch("turnstile_core.services.client_gateway_authorization.gateway_user_authorization",
              return_value=authorization),
    ):
        if state == "tampered":
            with pytest.raises(ValueError, match="MODEL_PROGRAM_UPGRADE_BINDING_CHANGED"):
                resolve_gateway_user_authorization(
                    grant, repo, Settings(database_url="postgresql:///isolated"),
                )
        else:
            projected, _ = resolve_gateway_user_authorization(
                grant, repo, Settings(database_url="postgresql:///isolated"),
            )
            assert projected.router_allowed_models == (
                (str(router["id"]),) if state == "registered" else ()
            )
            assert (str(router["id"]) in projected.role_allowed_models) is (state == "registered")
    assert publication["resource_manifest"]["fixed_route_program"] == original.model_dump(
        mode="json",
    )


@pytest.mark.parametrize("runtime_format,published_format,expected_profile", [
    ("openai_chat", "openai_chat", "openai-v1"),
    ("anthropic_messages", "openai_chat", "openai-v1"),
    ("openai_chat", "anthropic_messages", "anthropic-messages"),
    ("openai_responses", None, None),
])
def test_personal_router_protocol_uses_the_published_operation_not_its_name(
    runtime_format: str, published_format: str | None, expected_profile: str | None,
) -> None:
    from tests.platform.api.test_model_router_api import valid_definition
    from turnstile_core.domain.model_router import ModelRouter
    from turnstile_core.integrations.router_table_projection import (
        build_router_table_document,
        published_router_bindings,
    )

    service, repo, identity = client_service()
    selected = service.default_subscription(identity)
    model = next(row for row in repo.models if str(row["id"]) == selected["models"][0]["model_id"])
    model.update(
        model_key="claude-compatible", display_name="Claude compatible", family_key="claude",
    )
    runtime = next(row for row in repo.runtimes if row["id"] == model["runtime_id"])
    runtime.update(runtime_kind="openai_compatible", config={
        "api_format": runtime_format, "control_plane_managed": True,
        "path": "/chat/completions", "backend_path": "/openai/v1/chat/completions",
    })
    provider = next(row for row in repo.providers if row["id"] == model["provider_id"])
    provider.update(
        provider_kind="openai_compatible", endpoint_url="https://compatible.example.test",
    )
    publication = repo.gateway_publications[0]
    publication["desired_spec"]["discovery_models"] = [{"id": model["model_key"]}]
    if published_format is not None:
        publication["desired_spec"]["bindings"] = [{
            "model": {"model_key": model["model_key"]}, "api_format": published_format,
            "provider_kind": provider["provider_kind"], "runtime_kind": runtime["runtime_kind"],
            "runtime_config": {}, "routing_managed": True,
            "backend_path": "/openai/v1/chat/completions",
        }]
    publication["resource_manifest"] = {"fixed_route_program": {
        "router_enabled": True, "personal_router_enabled": True,
        "program": {"scope": {"target_id": selected["gateway_id"]}},
    }}
    router = repo.create_model_router(UUID(identity.id), identity.effective_user_id, {
        "name": "Protocol router", "description": "", "definition": valid_definition(model["id"]),
        "updated_by": identity.effective_user_id,
    })
    assert router is not None
    router_id = UUID(str(router["id"]))
    published = repo.publish_model_router(router_id, UUID(identity.id), identity.effective_user_id)
    assert published is not None
    assert repo.set_model_router_assignment(
        router_id, identity.effective_user_id, True, "fixture",
    )
    document = build_router_table_document(
        ModelRouter.model_validate(published), repo.registry(),
        published_bindings=published_router_bindings(publication, selected["gateway_id"]),
    )
    if expected_profile is None:
        assert document is None
    else:
        assert document is not None
        assert document["candidates_by_id"][str(model["id"])]["profile"] == expected_profile
    repo.user_model_policies[identity.effective_user_id] = {
        "user_id": identity.effective_user_id, "model_ids": [],
    }
    service.settings.client_gateway_enabled = True
    data = service.catalog({"id": uuid4(), "selection": selected}, identity, fresh=True)
    assert set(data["models"]) == ({str(router_id)} if expected_profile == "openai-v1" else set())


@pytest.mark.parametrize("role", ["owner", "member"])
def test_user_download_without_personal_budget_denies_before_creating_grant(
    role: Literal["owner", "member"],
) -> None:
    service, repo, identity = client_service()
    identity = replace(identity, role=role)
    repo.token_budgets.clear()
    issue = Mock()
    service.store.issue_download = issue  # type: ignore[method-assign]
    with pytest.raises(HTTPException) as denied:
        service.package(identity)
    assert denied.value.status_code == 403
    assert denied.value.detail == "暂未开通预算，请联系部门管理员。"
    issue.assert_not_called()


@pytest.mark.parametrize("budget_mode", ["tokens", "usd"])
@pytest.mark.parametrize("mode", ["audit", "block"])
def test_download_budget_gate_reads_configuration_not_balance_or_execution(
    monkeypatch: pytest.MonkeyPatch, budget_mode: str, mode: str,
) -> None:
    service, repo, identity = client_service()
    identity = replace(identity, governance_user_id="governance-person")
    repo.token_budgets.clear()
    period = datetime.now(UTC).date().replace(day=1)
    repo.upsert_token_budget(
        period, "user", identity.effective_user_id, "department-test",
        0 if budget_mode == "tokens" else None, 80, "fixture",
        budget_mode=budget_mode, usd_limit=Decimal("10") if budget_mode == "usd" else None,
    )
    repo.department_enforcement["department-test"] = {"mode": mode}
    monkeypatch.setattr(repo, "person_budget_state", Mock(
        side_effect=AssertionError("Download eligibility must not query usage or balance"),
    ))
    monkeypatch.setattr(service, "_execution_budget", Mock(
        side_effect=AssertionError("Download eligibility must not activate atomic execution"),
    ))
    assert service.has_personal_budget(identity)
    assert service.package(identity).startswith(b"PK")


@pytest.mark.parametrize("scope", ["organization", "department", "other-user", "past", "future"])
def test_only_current_month_own_personal_budget_qualifies(scope: str) -> None:
    service, repo, identity = client_service()
    repo.token_budgets.clear()
    now = datetime.now(UTC)
    period = date(now.year, now.month, 1)
    if scope == "past":
        period = date(now.year - 1, now.month, 1)
    elif scope == "future":
        period = date(now.year + 1, now.month, 1)
    repo.upsert_token_budget(
        period, scope if scope in {"organization", "department"} else "user",
        "someone-else" if scope == "other-user" else identity.effective_user_id,
        None, 1_000_000, 80, "fixture",
    )
    # The fixture still has valid application subscriptions; they do not qualify either.
    assert service.default_subscription(identity)["models"]
    assert not service.has_personal_budget(identity)


def test_repeated_direct_plugin_downloads_do_not_provision_gateway_subscriptions() -> None:
    service, _, identity = client_service()
    service.settings = service.settings.model_copy(update={"client_gateway_enabled": True})
    with patch.object(
        service, "gateway_credentials",
        side_effect=AssertionError("Downloading a ZIP must not provision an APIM subscription"),
    ) as credentials:
        assert service.package(identity).startswith(b"PK")
        assert service.package(identity).startswith(b"PK")
    credentials.assert_not_called()


@pytest.mark.parametrize("name", ["Test", "研发用户"])
def test_personal_package_has_bound_authorization_and_distinct_identity(name: str) -> None:
    service, _, identity = client_service()
    identity = replace(identity, name=name)
    archive_root = f"aigateway-proxy-user-{name}"
    with ZipFile(BytesIO(service.package(identity))) as archive:
        assert {entry.split("/", 1)[0] for entry in archive.namelist()} == {archive_root}
        config = json.loads(archive.read(f"{archive_root}/aigateway-user.config.json"))
        label = "test" if name == "Test" else "xn--oory84avxopxc"
        assert config["providerId"].startswith(f"aigateway-user-{label}-")
        assert config["userName"] == name
        assert config["name"] == f"AIGateway User · {name}"
        assert identity.id not in config["providerId"]
        assert UUID(identity.id).hex not in config["providerId"]
        assert config["userId"] == identity.id
        assert not {"subscriptionKey", "password"}.intersection(config)
        assert config["authorization"]["access"].startswith("tsca_")
        assert config["authorization"]["refresh"].startswith("tscr_")
        assert config["authorization"]["installationId"] == config["installationId"]
        assert config["selection"]["apim_subscription_id"] == "turnstile-dashboard"
        assert config["authorization"]["accountId"] == identity.name
        assert config["authorization"]["uid"] == identity.id
        assert config["catalog"]["models"]
        assert "images.mjs" in {name.rsplit("/", 1)[-1] for name in archive.namelist()}
        package = json.loads(archive.read(f"{archive_root}/package.json"))
        assert package["name"].startswith("opencode-aigateway-user-")
        assert package["version"] == USER_PLUGIN_VERSION
        assert f"{archive_root}/native-images.mjs" in archive.namelist()
        image_source = archive.read(f"{archive_root}/images.mjs").decode()
        assert "isAbsolute(entry.spec)" in image_source
        assert 'entry.spec?.startsWith("/")' not in image_source
        assert package["magpie"]["icon"] == config["icon"]
        assert f"{archive_root}/icons/icon.svg" in archive.namelist()
        icon_manifest = json.loads(archive.read(f"{archive_root}/icons/manifest.json"))
        assert config["iconRevision"] == icon_manifest["revision"]
        assert all((f.external_attr >> 16) & 0o777 == 0o600 for f in archive.infolist())


@pytest.mark.parametrize(("name", "label"), [
    ("Edwin", "Edwin"),
    ("研发用户", "研发用户"),
    ('../../研发 "Agent": A\\B\r\n', "研发-Agent-A-B"),
    ("..", "user"),
    ("03ba5bbc-07df-42bb-a13d-6faebf421ae2", "user"),
    ("", "test-example.com"),
    ("用户" * 100, "用户" * 13),
])
def test_user_archive_extracts_to_its_safe_download_name(
    tmp_path: Path, name: str, label: str,
) -> None:
    service, _, identity = client_service()
    identity = replace(identity, name=name)
    filename = service.package_filename(identity)
    archive_root = f"aigateway-proxy-user-{label}"
    assert filename == archive_root + ".zip"
    with ZipFile(BytesIO(service.package(identity))) as archive:
        assert archive.testzip() is None
        assert {entry.split("/", 1)[0] for entry in archive.namelist()} == {archive_root}
        archive.extractall(tmp_path)
    assert [path.name for path in tmp_path.iterdir()] == [archive_root]
    assert (tmp_path / archive_root / "package.json").is_file()
    assert (tmp_path / archive_root / "icons/icon.svg").is_file()
    config = json.loads((tmp_path / archive_root / "aigateway-user.config.json").read_text())
    assert config["userId"] == identity.id


def test_member_default_uses_the_actual_platform_credential_not_owned_name_order() -> None:
    service, repo, owner = client_service()
    member = replace(owner, role="member", id=str(uuid4()), email="member@example.com")
    selected = service.default_subscription(member)
    assert selected["apim_subscription_id"] == "turnstile-dashboard"
    assert selected["models"]
    application = repo.get_gateway_application(UUID(selected["application_id"]))
    assert application is not None and application["owner_id"] is None
    assert service.subscription_credential(selected) == "platform-primary"
    repo.gateway_applications[0]["owner_id"] = member.email
    assert service.default_subscription(member)["apim_subscription_id"] == "turnstile-dashboard"


@pytest.mark.parametrize("role", ["owner", "member"])
@pytest.mark.parametrize("state", [
    "active", "failed", "stale-base", "wrong-alias", "disabled-route", "unbound", "unassigned",
    "wrong-target", "cached-alias",
])
def test_personal_catalog_includes_an_active_independent_model_route(
    role: Literal["owner", "member"], state: str,
) -> None:
    service, repository, identity = client_service()
    gateway = repository.gateways[0]
    available = service.default_subscription(identity)["models"]
    selected_id = next(item["model_id"] for item in available if "chat" in item["capabilities"])
    model = next(item for item in repository.models if str(item["id"]) == selected_id)
    identity = replace(identity, role=role)
    runtime = next(item for item in repository.runtimes if item["id"] == model["runtime_id"])
    base_id = repository.effective_gateway_releases[gateway["id"]]
    repository.apim_targets[gateway["id"]] = {"id": gateway["id"]}
    deployment_id = uuid4()
    repository.gateway_deployments[deployment_id] = {
        "id": deployment_id,
        "apim_target_id": gateway["id"],
        "kind": "managed",
        "native_gateway_id": "managed",
        "endpoint_url": gateway["base_url"],
        "retired_at": None,
        "declared_state": "present",
    }
    repository.gateway_publications[0]["desired_spec"] = {
        "bindings": [], "discovery_models": [],
    }
    publication_id = uuid4()
    repository.gateway_publications.append({
        "id": publication_id,
        "gateway_profile_id": gateway["id"],
        "status": "active",
        "publication_kind": "model_add",
        "base_release_id": base_id,
        "desired_spec": {"bindings": [{
            "logical_model_id": str(model["id"]),
            "runtime_id": str(runtime["id"]),
            "model": {"model_key": model["model_key"]},
        }]},
        "resource_manifest": {"model_route_addition": {
            "version": 1,
            "program_release_id": str(base_id),
            "alias": model["model_key"],
        }},
    })
    route_binding = repository.upsert_apim_target_route_binding(ApimTargetRouteBinding(
        id=uuid4(), logical_model_id=model["id"], apim_target_id=gateway["id"],
        runtime_id=runtime["id"], is_default_serving=True,
        current_publication_id=publication_id,
    ))
    assert repository.invocation_route(runtime["id"], model["id"]) is not None
    cached_selection = service.default_subscription(identity)
    cached_model = cached_selection["models"][0]
    publication = repository.gateway_publications[-1]
    if state == "failed":
        publication["status"] = "failed"
    elif state == "stale-base":
        publication["base_release_id"] = uuid4()
    elif state == "wrong-alias":
        publication["resource_manifest"]["model_route_addition"]["alias"] = "other-model"
    elif state == "disabled-route":
        repository.apim_target_route_bindings[route_binding["id"]]["enabled"] = False
        repository.apim_target_route_bindings[route_binding["id"]]["is_default_serving"] = False
    elif state == "unbound":
        repository.apim_target_route_bindings.clear()
    elif state == "unassigned":
        repository.user_model_policies[identity.effective_user_id] = {
            "user_id": identity.effective_user_id, "model_ids": [],
        }
    elif state == "wrong-target":
        cached_selection["gateway_id"] = str(uuid4())
    elif state == "cached-alias":
        cached_model["id"] = "stale-model-alias"
    if state != "active":
        if state not in {"wrong-target", "cached-alias"}:
            with pytest.raises(HTTPException) as denied:
                service.default_subscription(identity)
            assert denied.value.status_code == 409
        with pytest.raises(HTTPException) as revoked:
            service.validate_model(identity, cached_selection, cached_model)
        assert revoked.value.status_code == 403
        return
    selected = service.default_subscription(identity)
    assert {item["model_id"] for item in selected["models"]} == {str(model["id"])}
    service.validate_model(identity, selected, selected["models"][0])


def test_catalog_protocol_aliases_and_live_empty_policy() -> None:
    service, repo, owner = client_service()
    choice = service.default_subscription(owner)
    grant = {"id": uuid4(), "selection": choice}
    data = service.catalog(grant, owner)
    assert data["models"] and data["aliases"]
    assert data["user"] == {"id": owner.id, "name": owner.name}
    repo.user_model_policies[owner.email] = {"user_id": owner.email, "model_ids": []}
    assert service.catalog(grant, owner, fresh=True)["models"] == {}


@pytest.mark.parametrize("access", [
    "assigned", "revoked", "disabled", "role_denied", "application_denied",
])
def test_personal_catalog_includes_only_its_authorized_native_routers(access: str) -> None:
    from tests.platform.api.test_model_router_api import valid_definition

    service, repo, identity = client_service()
    identity = replace(identity, role="member", governance_user_id="router-assignee")
    selected = service.default_subscription(identity)
    model_id = UUID(selected["models"][0]["model_id"])
    owner_id = uuid4()
    router = repo.create_model_router(owner_id, "router-owner@example.test", {
        "name": "Assigned personal router", "description": "",
        "definition": valid_definition(model_id), "updated_by": "router-owner@example.test",
    })
    assert router is not None
    router_id = UUID(str(router["id"]))
    assert repo.publish_model_router(router_id, owner_id, "router-owner@example.test")
    assert repo.set_model_router_assignment(
        router_id, identity.effective_user_id, True, "fixture",
    )
    repo.user_model_policies[identity.effective_user_id] = {
        "user_id": identity.effective_user_id, "model_ids": [],
    }
    repo.gateway_publications[0]["resource_manifest"] = {"fixed_route_program": {
        "router_enabled": True, "personal_router_enabled": True,
        "program": {"scope": {"target_id": selected["gateway_id"]}},
    }}
    if access == "revoked":
        repo.set_model_router_assignment(router_id, identity.effective_user_id, False, "fixture")
    elif access == "disabled":
        repo.disable_model_router(router_id, owner_id, "fixture")
    elif access == "role_denied":
        next(m for m in repo.models if m["id"] == model_id)["allowed_roles"] = ["owner"]
    elif access == "application_denied":
        repo.update_gateway_application_model_access(
            UUID(selected["application_id"]), "restricted", [], "fixture",
        )
    service.settings.client_gateway_enabled = True
    data = service.catalog({"id": uuid4(), "selection": selected}, identity, fresh=True)
    if access == "assigned":
        assert set(data["models"]) == {str(router_id)}
        exported = data["models"][str(router_id)]
        assert exported["name"] == router["name"]
        assert exported["provider"]["api"] == selected["base_url"]
        assert exported["provider"]["npm"] == "@ai-sdk/openai-compatible"
        assert exported["cost"] is None
        assert exported["limit"]["context"] > 0
        assert data["aliases"][str(router_id)] == str(router_id)
    else:
        assert data["models"] == {}
    gateway = gateway_identity().model_copy(update={
        "user_id": UUID(identity.id), "person_id": identity.effective_user_id,
        "application_id": UUID(selected["application_id"]),
        "gateway_profile_id": UUID(selected["gateway_id"]),
    })
    state = GatewayUserGrantState(
        identity=gateway, active=True, expires_at=datetime.now(UTC) + timedelta(seconds=90),
    )
    with (
        patch("turnstile_core.services.client_gateway_authorization.directory_store"),
        patch("turnstile_core.services.client_gateway_authorization.catalog_for"),
        patch("turnstile_core.services.client_gateway_authorization.gateway_user_authorization",
              return_value=state),
    ):
        projected, _ = resolve_gateway_user_authorization({
            "user_id": gateway.user_id, "email": identity.email, "role": identity.role,
            "application_id": gateway.application_id,
            "source_subscription_id": UUID(selected["subscription_id"]),
            "gateway_profile_id": gateway.gateway_profile_id,
            "authorization_kind": "platform_default",
        }, repo, Settings(database_url="postgresql:///isolated"))
    assert (str(router_id) in projected.router_allowed_models) is (access == "assigned")


def test_platform_secondary_and_configured_gateway_key_take_precedence() -> None:
    service, repo, owner = client_service()
    service.settings.apim_dashboard_subscription_key = SecretStr("platform-secondary")
    selected = service.default_subscription(owner)
    assert selected["apim_subscription_id"] == "turnstile-dashboard"
    assert service.subscription_credential(selected) == "platform-secondary"
    repo.gateways[0]["credential_ciphertext"] = service.cipher.encrypt("primary-secret")
    assert service.default_subscription(owner)["apim_subscription_id"] == "cc-switch"


def test_unknown_platform_key_fails_closed_instead_of_choosing_an_owned_application() -> None:
    service, _, owner = client_service()
    service.settings.apim_dashboard_subscription_key = SecretStr("unknown")
    with pytest.raises(HTTPException) as denied:
        service.default_subscription(owner)
    assert denied.value.status_code == 409


def test_existing_user_selection_remains_bound_until_reauthentication() -> None:
    service, _, owner = client_service()
    old = next(x for x in service.subscriptions(owner) if x["apim_subscription_id"] == "cc-switch")
    grant = {"id": uuid4(), "selection": old}
    assert service.catalog(grant, owner)["selection"]["subscription_id"] == old["subscription_id"]
    assert service.default_subscription(owner)["apim_subscription_id"] == "turnstile-dashboard"


def test_model_permission_revocation_is_checked_even_with_cached_catalog() -> None:
    service, repo, owner = client_service()
    selected = service.default_subscription(owner)
    model = selected["models"][0]
    service.validate_model(owner, selected, model)
    repo.user_model_policies[owner.email] = {"user_id": owner.email, "model_ids": []}
    with pytest.raises(HTTPException) as denied:
        service.validate_model(owner, selected, model)
    assert denied.value.status_code == 403


@pytest.mark.parametrize("mode", ["audit", "block"])
def test_usage_shows_only_the_verified_personal_monthly_budget(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    service, repo, owner = client_service()
    owner = replace(owner, governance_user_id="person@example.com")
    personal = Mock(return_value={"used_tokens": 22555, "token_limit": 60000000, "mode": mode})
    application = Mock(side_effect=AssertionError("Usage must not read the shared application"))
    selection = Mock(side_effect=AssertionError("Usage must not depend on a subscription"))
    monkeypatch.setattr(repo, "person_budget_state", personal)
    monkeypatch.setattr(service.applications, "application", application)
    monkeypatch.setattr(service, "selected", selection)

    result = service.usage({"id": uuid4(), "selection": {"application_id": str(uuid4())}}, owner)

    assert result["user"] == "Test"
    assert len(result["windows"]) == 1
    window = result["windows"][0]
    assert window["name"] == "个人月度 Token"
    assert window["amount"] == 22555
    assert window["limit"] == 60000000
    assert window["unit"] == "tokens"
    assert window["used"] == pytest.approx(22555 / 60000000 * 100)
    assert window["aside"] is (mode == "audit")
    start = datetime.fromisoformat(result["as_of"]).date().replace(day=1)
    end = date(start.year + 1, 1, 1) if start.month == 12 else date(start.year, start.month + 1, 1)
    personal.assert_called_once_with("person@example.com", start, end)
    assert window["resetsAt"] == datetime(end.year, end.month, 1, tzinfo=UTC).isoformat()
    assert window["span"] == (end - start).days * 86400
    application.assert_not_called()
    selection.assert_not_called()


def test_usage_without_personal_budget_does_not_fall_back_to_an_application(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo, owner = client_service()
    monkeypatch.setattr(repo, "person_budget_state", Mock(return_value=None))
    application = Mock(side_effect=AssertionError("No shared allowance fallback"))
    monkeypatch.setattr(service.applications, "application", application)

    result = service.usage({"id": uuid4(), "selection": {}}, owner)

    assert result["windows"] == []
    assert result["balance"] == "未配置额度"
    assert result["signIn"] == "kept"
    application.assert_not_called()


def test_usd_personal_usage_retains_exact_costs_and_counts_reserved_amounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo, owner = client_service()
    monkeypatch.setattr(repo, "person_budget_state", Mock(return_value={
        "budget_mode": "usd", "token_limit": None, "used_tokens": 0, "mode": "block",
    }))
    monkeypatch.setattr(service, "_execution_budget", Mock(return_value={
        "budget_mode": "usd", "ledger_status": "current", "policy_pending": False,
        "usd_limit": Decimal("10"), "used_usd": Decimal("0.12345678901234"),
        "pending_reserved_usd": Decimal("0.2"), "finalized_upper_bound_usd": Decimal("0.1"),
        "enforce": True, "ledger_version": 3,
    }))
    result = service.usage({"id": uuid4()}, owner)
    assert result["quota_contract_version"] == 2
    assert result["budget"]["confirmed"] == "0.12345678901234"
    assert result["budget"]["available"] == "9.57654321098766"
    assert result["windows"][0]["name"] == "个人月度 USD"
    assert result["windows"][0]["unit"] == "USD"
    assert result["windows"][0]["amount"] == pytest.approx(0.42345678901234)
    assert result["windows"][0]["aside"] is False


@pytest.mark.parametrize("view", [None, {"ledger_status": "unavailable"}, {
    "ledger_status": "current", "budget_mode": "usd", "policy_pending": True,
}])
def test_usd_usage_never_invents_zero_for_an_unverified_or_pending_scope(
    monkeypatch: pytest.MonkeyPatch, view: Any,
) -> None:
    service, repo, owner = client_service()
    monkeypatch.setattr(repo, "person_budget_state", Mock(return_value={
        "budget_mode": "usd", "token_limit": None, "used_tokens": 0, "mode": "block",
    }))
    monkeypatch.setattr(service, "_execution_budget", Mock(return_value=view))
    with pytest.raises(HTTPException) as error:
        service.usage({"id": uuid4()}, owner)
    assert error.value.status_code == 503


def test_personal_usd_catalog_requires_verified_operation_model_identity_and_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo, owner = client_service()
    status = {"budget_mode": "usd", "policy_revision": 1}
    monkeypatch.setattr(service, "_personal_execution_status", lambda *_: status)
    models = repo.models
    publication = repo.gateway_publications[0]
    contracts = {
        m["model_key"]: ModelCountContract(
            model_id=m["id"], algorithm="request_total_ceiling_v1", output_field="none",
            request_token_ceiling=100000, evidence_sha256="a" * 64,
            verified_at=datetime.now(UTC),
        ) for m in models
    }
    snapshot = BudgetPublicationContracts(
        publication_id=publication["id"], gateway_profile_id=repo.gateways[0]["id"], epoch=uuid4(),
        release_spec_sha256="b" * 64, binding_sha256={}, model_contracts=contracts,
    )
    publication["resource_manifest"] = {"budget_contracts": snapshot.model_dump(mode="json")}
    selected = service.default_subscription(owner)
    assert selected["models"]
    first = selected["models"][0]["id"]
    raw_contracts = publication["resource_manifest"]["budget_contracts"]["model_contracts"]
    for contract in raw_contracts.values():
        contract["model_id"] = str(uuid4())
    # A new policy revision invalidates the catalogue cache; old assignments cannot leak through.
    status["policy_revision"] = 2
    assert all(not item["models"] for item in service.subscriptions(owner))
    matching = next(m for m in models if m["model_key"] == first)
    raw = raw_contracts[first]
    raw.update(model_id=str(matching["id"]), algorithm="legacy_request_estimate_v1",
               output_field="max_tokens", request_token_ceiling=None, output_estimate=4096)
    status["policy_revision"] = 3
    assert all(not item["models"] for item in service.subscriptions(owner))
    raw.update(algorithm="request_total_ceiling_v1", output_field="none",
               request_token_ceiling=100000, output_estimate=None)
    with monkeypatch.context() as patch:
        patch.setattr(ModelPrice, "from_registry", lambda *_: None)
        status["policy_revision"] = 4
        assert all(not item["models"] for item in service.subscriptions(owner))
    status.update(budget_mode="tokens", policy_revision=5)
    assert first in {m["id"] for m in service.default_subscription(owner)["models"]}


def test_personal_usage_keeps_the_sixty_second_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    service, repo, owner = client_service()
    personal = Mock(return_value={"used_tokens": 10, "token_limit": 100, "mode": "audit"})
    clock = Mock(return_value=10)
    monkeypatch.setattr(repo, "person_budget_state", personal)
    monkeypatch.setattr("backend.services.client_user.time.monotonic", clock)
    grant = {"id": uuid4(), "selection": None}
    first = service.usage(grant, owner)
    personal.return_value = {"used_tokens": 20, "token_limit": 100, "mode": "audit"}
    clock.return_value = 69
    assert service.usage(grant, owner) == first
    personal.assert_called_once()
    clock.return_value = 71
    assert service.usage(grant, owner)["windows"][0]["amount"] == 20
    assert personal.call_count == 2
    assert first["cache_seconds"] == 60


def test_personal_usage_control_bypasses_cache_and_updates_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, repo, owner = client_service()
    personal = Mock(return_value={"used_tokens": 10, "token_limit": 100, "mode": "audit"})
    monkeypatch.setattr(repo, "person_budget_state", personal)
    grant = {"id": uuid4(), "selection": None}
    assert service.usage(grant, owner)["windows"][0]["aside"] is True
    personal.return_value = {"used_tokens": 20, "token_limit": 100, "mode": "block"}
    assert service.usage(grant, owner)["windows"][0]["aside"] is True
    fresh = service.usage(grant, owner, fresh=True)
    assert fresh["windows"][0]["aside"] is False
    assert fresh["windows"][0]["amount"] == 20
    assert service.usage(grant, owner) == fresh
    assert personal.call_count == 2
