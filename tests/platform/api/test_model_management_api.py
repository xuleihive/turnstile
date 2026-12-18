from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from datetime import UTC, datetime
from typing import Literal, cast
from unittest.mock import Mock, patch
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from backend.api import (
    app,
    control_plane_service,
    runtime_service,
)
from backend.http.dependencies import get_repository
from backend.http.publication_auth import require_publication_owner
from backend.http.service_dependencies import model_availability_service
from backend.http.session import SessionIdentity, get_auth_store, require_authenticated_session
from backend.services.runtime_service import ModelRuntimeService
from tests.backend.model_platform.control_plane_support import (
    activate_publication,
    transition_publication,
)
from tests.backend.model_platform.test_gateway_targets import TARGET, target
from tests.backend.model_platform.test_image_publication import image_publication
from tests.platform.api.api_support import MEMBER_SESSION, OWNER_SESSION, StubAuthStore
from turnstile_core.config import Settings, get_settings
from turnstile_core.domain.control_plane import (
    GatewayPublication,
    GatewayPublicationCreate,
    ModelTarget,
)
from turnstile_core.domain.gateway_targets import SelfHostedGatewayBootstrap
from turnstile_core.domain.model_availability import (
    ModelAvailabilityConflict,
    ModelAvailabilityOperation,
    ModelAvailabilityReadback,
    ModelAvailabilityUnavailable,
)
from turnstile_core.integrations.apim_control_plane import ApimPolicyCompiler
from turnstile_core.persistence.in_memory import InMemoryRepository
from turnstile_core.security import CredentialCipher
from turnstile_core.services.control_plane import (
    ControlPlaneNotFoundError,
    GatewayControlPlaneService,
)
from turnstile_core.services.model_availability import ModelAvailabilityService

client = TestClient(app)


@pytest.fixture
def publication_api() -> Iterator[InMemoryRepository]:
    repository = InMemoryRepository()
    owner = SessionIdentity(
        id="owner-id",
        email="owner@contoso.com",
        name="Owner",
        role="owner",
        method="password",
        session_expires_at=datetime(2026, 8, 17, tzinfo=UTC),
    )
    service = GatewayControlPlaneService(
        repository,
        CredentialCipher(Fernet.generate_key()),
        apim_principal_id="00000000-0000-0000-0000-000000000705",
        image_generation_defaults=Settings().image_generation_defaults,
        image_generation_enabled=True,
    )
    app.dependency_overrides[get_repository] = lambda: repository
    app.dependency_overrides[control_plane_service] = lambda: service
    app.dependency_overrides[require_authenticated_session] = lambda: owner
    app.dependency_overrides[require_publication_owner] = lambda: "owner@contoso.com"
    yield repository
    app.dependency_overrides.pop(get_repository, None)
    app.dependency_overrides.pop(control_plane_service, None)
    app.dependency_overrides.pop(require_authenticated_session, None)
    app.dependency_overrides.pop(require_publication_owner, None)


def test_availability_api_reports_uninstalled_storage_without_mutating_models(
    publication_api: InMemoryRepository,
) -> None:
    before = deepcopy(publication_api.models)
    response = client.get("/api/v1/model-management/model-availability")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "model_availability_unavailable"
    assert response.headers["Cache-Control"] == "no-store"
    assert publication_api.models == before


def test_superseded_initial_installation_keeps_release_history_readable(
    publication_api: InMemoryRepository,
) -> None:
    from tests.backend.model_platform.test_storage_route_contracts import (
        empty_installation_record,
    )

    installation = {**empty_installation_record(), "status": "superseded"}
    for field in ("id", "gateway_profile_id"):
        installation[field] = UUID(installation[field])
    publication_api.gateway_publications.append(installation)
    release_id = str(installation["id"])

    responses = (
        client.get("/api/v1/model-management/publications?limit=50"),
        client.get(f"/api/v1/model-management/publications/{release_id}"),
        client.get("/api/v1/model-management/releases?limit=100"),
        client.get(f"/api/v1/model-management/releases/{release_id}"),
    )

    assert [response.status_code for response in responses] == [200, 200, 200, 200]
    for listing in (responses[0], responses[2]):
        assert [item["id"] for item in listing.json()["items"]] == [release_id]
    assert responses[1].json()["status"] == responses[3].json()["status"] == "superseded"


def test_availability_api_returns_versioned_operation_without_claiming_effective_success(
    publication_api: InMemoryRepository,
) -> None:
    model_id, operation_id, intent_id = UUID(int=20), UUID(int=21), UUID(int=22)
    now = datetime.now(UTC)
    operation = ModelAvailabilityOperation(
        id=operation_id, model_id=model_id, idempotency_key=intent_id, expected_revision=1,
        desired_revision=2, desired_enabled=False, created_by="owner@contoso.com",
        created_at=now, updated_at=now, status="pending",
    )
    state = ModelAvailabilityReadback(
        model_id=model_id, desired_enabled=False, desired_revision=2, status="pending",
        effective_enabled=True, effective_revision=1, verified_at=now, operation=operation,
    )
    service = Mock(spec=ModelAvailabilityService)
    service.inventory.return_value = [state]
    service.read.return_value = state
    service.change.return_value = operation
    service.operation.return_value = operation
    service.retry.return_value = operation
    path = f"/api/v1/model-management/models/{model_id}/availability"
    operations = f"/api/v1/model-management/model-availability/operations/{operation_id}"
    payload = {"enabled": False, "expected_revision": 1, "idempotency_key": str(intent_id)}
    with patch.dict(app.dependency_overrides, {model_availability_service: lambda: service}):
        listed = client.get("/api/v1/model-management/model-availability")
        readback = client.get(path)
        accepted = client.put(path, json=payload)
        progress = client.get(operations)
        retry = client.post(operations + "/retry", json={"expected_revision": 2})
    assert listed.json()["items"][0]["status"] == "pending"
    assert readback.json()["effective_enabled"] is True
    assert readback.json()["desired_enabled"] is False
    for response in (accepted, retry):
        assert response.status_code == 202
        assert response.headers["Location"] == operations
        assert response.json()["status_url"] == operations
        assert response.json()["operation"]["status"] == "pending"
    for response in (listed, readback, accepted, progress, retry):
        assert response.headers["Cache-Control"] == "no-store"
    service.change.assert_called_once()
    assert service.change.call_args.args[0] == model_id
    assert service.change.call_args.args[1].idempotency_key == intent_id
    assert service.change.call_args.args[2] == "owner@contoso.com"
    service.retry.assert_called_once_with(operation_id, 2, "owner@contoso.com")


@pytest.mark.parametrize("method,path", [
    ("GET", "model-availability"),
    ("GET", f"models/{UUID(int=20)}/availability"),
    ("PUT", f"models/{UUID(int=20)}/availability"),
    ("GET", f"model-availability/operations/{UUID(int=21)}"),
    ("POST", f"model-availability/operations/{UUID(int=21)}/retry"),
])
@pytest.mark.parametrize("access", ["anonymous", "member"])
def test_availability_endpoints_reject_unentitled_sessions_before_service_calls(
    publication_api: InMemoryRepository, method: str, path: str, access: str,
) -> None:
    owner = app.dependency_overrides[require_authenticated_session]()

    def identity() -> SessionIdentity:
        if access == "anonymous":
            raise HTTPException(status_code=401, detail="Sign in required")
        return SessionIdentity(id=owner.id, email=owner.email, name=owner.name, role="member",
                               method=owner.method, session_expires_at=owner.session_expires_at)

    service = Mock(spec=ModelAvailabilityService)
    with patch.dict(app.dependency_overrides, {
        require_authenticated_session: identity, model_availability_service: lambda: service,
    }):
        response = client.request(method, "/api/v1/model-management/" + path, json={})
    assert response.status_code == (401 if access == "anonymous" else 403)
    assert service.method_calls == []


@pytest.mark.parametrize("listing", [True, False])
@pytest.mark.parametrize("directory_source", ["legacy", "database"])
def test_model_readers_receive_availability_without_management_details(
    publication_api: InMemoryRepository, listing: bool,
    directory_source: Literal["legacy", "database"],
) -> None:
    model_id, operation_id = UUID(int=20), UUID(int=21)
    now = datetime.now(UTC)
    operation = ModelAvailabilityOperation(
        id=operation_id, model_id=model_id, idempotency_key=UUID(int=22),
        expected_revision=1, desired_revision=2, desired_enabled=False,
        created_by="owner@contoso.com", created_at=now, updated_at=now, status="pending",
    )
    state = ModelAvailabilityReadback(
        model_id=model_id, desired_enabled=False, desired_revision=2, status="pending",
        effective_enabled=True, effective_revision=1, verified_at=now,
        command_ready=True, operation=operation,
    )
    owner = app.dependency_overrides[require_authenticated_session]()
    reader = SessionIdentity(
        id=owner.id, email=owner.email, name=owner.name, role="member",
        method=owner.method, session_expires_at=owner.session_expires_at,
        menu_permissions=("models",),
    )
    service = Mock(spec=ModelAvailabilityService)
    service.inventory.return_value = [state]
    service.read.return_value = state
    with patch.dict(app.dependency_overrides, {
        require_authenticated_session: lambda: reader,
        model_availability_service: lambda: service,
        get_settings: lambda: Settings(directory_source=directory_source),
    }):
        path = "/api/v1/model-management/model-availability" if listing else (
            f"/api/v1/model-management/models/{model_id}/availability"
        )
        response = client.get(path)
    if directory_source == "legacy":
        assert response.status_code == 403
        assert service.method_calls == []
        return
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.json()["items"][0] if listing else response.json()
    assert payload["model_id"] == str(model_id)
    assert payload["desired_enabled"] is False and payload["effective_enabled"] is True
    assert payload["desired_revision"] == 2 and payload["effective_revision"] == 1
    assert payload["command_ready"] is False and payload["operation"] is None
    assert state.command_ready is True and state.operation == operation


@pytest.mark.parametrize("method,path", [
    ("PUT", f"models/{UUID(int=20)}/availability"),
    ("GET", f"model-availability/operations/{UUID(int=21)}"),
    ("POST", f"model-availability/operations/{UUID(int=21)}/retry"),
])
def test_model_read_entitlement_does_not_grant_availability_commands(
    publication_api: InMemoryRepository, method: str, path: str,
) -> None:
    owner = app.dependency_overrides[require_authenticated_session]()
    reader = SessionIdentity(
        id=owner.id, email=owner.email, name=owner.name, role="member",
        method=owner.method, session_expires_at=owner.session_expires_at,
        menu_permissions=("models",),
    )
    service = Mock(spec=ModelAvailabilityService)
    with patch.dict(app.dependency_overrides, {
        require_authenticated_session: lambda: reader,
        model_availability_service: lambda: service,
    }):
        response = client.request(method, "/api/v1/model-management/" + path, json={})
    assert response.status_code == 403
    assert service.method_calls == []


@pytest.mark.parametrize("method,path", [
    ("PUT", f"models/{UUID(int=20)}/availability"),
    ("POST", f"model-availability/operations/{UUID(int=21)}/retry"),
])
def test_availability_commands_reject_cross_origin(
    publication_api: InMemoryRepository, method: str, path: str,
) -> None:
    response = client.request(method, "/api/v1/model-management/" + path,
                              json={}, headers={"Origin": "https://foreign.example.test"})
    assert response.status_code == 403


@pytest.mark.parametrize("change", [
    {"enabled": "unit-secret"}, {"enabled": 1}, {"expected_revision": 1.5},
    {"expected_revision": True}, {"expected_revision": 2147483648},
    {"idempotency_key": "not-an-id"}, {"unexpected": "unit-secret"},
])
def test_availability_commands_reject_coercion_and_redact_validation_input(
    publication_api: InMemoryRepository, change: dict[str, object],
) -> None:
    response = client.put(f"/api/v1/model-management/models/{UUID(int=20)}/availability", json={
        "enabled": False, "expected_revision": 1, "idempotency_key": str(UUID(int=22)), **change,
    })
    assert response.status_code == 422
    assert "unit-secret" not in response.text
    assert all("input" not in issue for issue in response.json()["detail"])


@pytest.mark.parametrize("error,status,code", [
    (ModelAvailabilityConflict("Version changed"), 409, "model_availability_conflict"),
    (ModelAvailabilityUnavailable("unit-secret"), 503, "model_availability_unavailable"),
])
def test_availability_command_failures_never_report_accepted_success(
    publication_api: InMemoryRepository, error: Exception, status: int, code: str,
) -> None:
    service = Mock(spec=ModelAvailabilityService)
    service.change.side_effect = error
    with patch.dict(app.dependency_overrides, {model_availability_service: lambda: service}):
        response = client.put(f"/api/v1/model-management/models/{UUID(int=20)}/availability", json={
            "enabled": False, "expected_revision": 1, "idempotency_key": str(UUID(int=22)),
        })
    assert response.status_code == status and response.json()["detail"]["code"] == code
    assert "unit-secret" not in response.text
    assert response.headers["Cache-Control"] == "no-store"


def test_gateway_creation_api_generates_identity_and_retries_the_same_request(
    publication_api: InMemoryRepository,
) -> None:
    publication_api.upsert_apim_target(target(
        capabilities={"self_hosted_gateway": "supported"}, drift_state="in_sync",
        last_inventory_sync_at=datetime.now(UTC),
    ))
    service = GatewayControlPlaneService(
        publication_api, self_hosted_gateway_provisioning_enabled=True,
    image_generation_enabled=True)
    app.dependency_overrides[control_plane_service] = lambda: service
    path = f"/api/v1/model-management/apim-targets/{TARGET}/self-hosted-gateway-provisions"
    payload = {"display_name": "New Docker gateway", "endpoint_url": "https://edge.example.test/unit/llm",
               "endpoint_control_confirmed": True}
    headers = {"Idempotency-Key": str(UUID(int=101))}
    assert client.post(path, json=payload).status_code == 422
    created = client.post(path, json=payload, headers=headers)
    assert created.status_code == 202
    operation = created.json()["operation"]
    assert operation["semantic_preview"]["native_gateway_id"].startswith("turnstile-")
    repeated = client.post(path, json=payload, headers=headers)
    assert repeated.json()["operation"]["id"] == operation["id"]
    assert len(publication_api.gateway_release_operations) == 1
    assert publication_api.gateway_deployments == {}
    jobs = client.get("/api/v1/model-management/self-hosted-gateway-provisions").json()
    assert jobs["items"][0]["id"] == operation["id"]
    prior = publication_api.gateway_release_operations[0]
    prior.update(
        status="failed", error_code="missing_permission", error_message="Grant required rights",
    )
    retried = client.post(
        f"/api/v1/model-management/self-hosted-gateway-provisions/{operation['id']}/retry",
    )
    assert retried.status_code == 202
    assert retried.json()["operation"]["id"] == operation["id"]
    assert retried.json()["operation"]["status"] == "queued"
    assert retried.json()["operation"]["audit"][-1]["detail"]["error_code"] == "missing_permission"
    assert publication_api.gateway_release_operation_secrets == {}


@pytest.mark.parametrize("access", ["anonymous", "member", "foreign-origin"])
@pytest.mark.parametrize("action", ["create", "retry", "bootstrap"])
def test_gateway_provision_endpoints_preserve_owner_and_origin_guards(
    publication_api: InMemoryRepository, access: str, action: str,
) -> None:
    owner = app.dependency_overrides[require_authenticated_session]()

    def identity() -> SessionIdentity:
        if access == "anonymous":
            raise HTTPException(status_code=401, detail="Sign in required")
        return SessionIdentity(
            id=owner.id, email=owner.email, name=owner.name,
            role="member" if access == "member" else "owner", method=owner.method,
            session_expires_at=owner.session_expires_at,
        )

    paths = {
        "create": f"apim-targets/{TARGET}/self-hosted-gateway-provisions",
        "retry": f"self-hosted-gateway-provisions/{UUID(int=101)}/retry",
        "bootstrap": f"self-hosted-gateways/{UUID(int=102)}/bootstrap",
    }
    headers = {"Idempotency-Key": str(UUID(int=103))}
    if access == "foreign-origin":
        headers["Origin"] = "https://foreign.example.test"
    with patch.dict(app.dependency_overrides, {require_authenticated_session: identity}):
        response = client.post(
            "/api/v1/model-management/" + paths[action], json={}, headers=headers,
        )
    assert response.status_code == (401 if access == "anonymous" else 403)
    assert publication_api.gateway_release_operations == []


def test_gateway_bootstrap_response_is_not_cached_and_never_uses_model_keys(
    publication_api: InMemoryRepository,
) -> None:
    service = GatewayControlPlaneService(publication_api, image_generation_enabled=True)
    app.dependency_overrides[control_plane_service] = lambda: service
    result = SelfHostedGatewayBootstrap.model_validate({
        "deployment_id": UUID(int=104), "native_gateway_id": "turnstile-generated",
        "configuration_endpoint": "https://unit.configuration.azure-api.net",
        "expires_at": "2026-10-01T00:00:00Z", "image": "official-pinned-image",
        "environment_file_name": "turnstile-generated.env",
        "environment_file": "config.service.auth=GatewayKey unit-bootstrap-secret",
        "docker_command": "docker run --env-file turnstile-generated.env official-image",
        "renewal_command": "docker stop turnstile-generated && docker rm turnstile-generated",
    })
    with patch.object(service, "self_hosted_gateway_bootstrap", return_value=result) as bootstrap:
        response = client.post(
            f"/api/v1/model-management/self-hosted-gateways/{UUID(int=104)}/bootstrap",
            json={"endpoint_control_confirmed": True, "expires_in_hours": 24},
        )
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store, private"
    assert response.headers["Pragma"] == "no-cache"
    assert bootstrap.call_args.args[1].expires_in_hours == 24
    assert "unit-bootstrap-secret" in response.json()["environment_file"]
    assert "unit-bootstrap-secret" not in response.json()["docker_command"]
    assert publication_api.gateway_release_operation_secrets == {}


@pytest.mark.parametrize("deployment_name", ["   ", "\t\n"])
def test_invalid_image_deployment_returns_conflict_without_publication(
    publication_api: InMemoryRepository, deployment_name: str
) -> None:
    service = GatewayControlPlaneService(
        publication_api, apim_principal_id="unit-principal"
    , image_generation_enabled=True)
    app.dependency_overrides[control_plane_service] = lambda: service
    payload = image_publication(publication_api).model_dump(mode="json")
    payload["model"]["deployment_name"] = deployment_name
    response = client.post("/api/v1/model-management/publications", json=payload)
    assert response.status_code == 409
    assert publication_api.gateway_publications == []
    assert publication_api.gateway_publication_outbox == []


@pytest.fixture
def management_runtime_service(
    publication_api: InMemoryRepository,
) -> Iterator[ModelRuntimeService]:
    service = ModelRuntimeService(
        publication_api,
        Settings(
            production=True,
            credential_encryption_key=SecretStr(Fernet.generate_key().decode()),
            apim_principal_id="00000000-0000-0000-0000-000000000705",
            image_generation_enabled=True,
        ),
    )
    app.dependency_overrides[runtime_service] = lambda: service
    yield service
    app.dependency_overrides.pop(runtime_service, None)


@pytest.fixture
def owner_cookie_management_api(
    management_runtime_service: ModelRuntimeService,
) -> Iterator[ModelRuntimeService]:
    app.dependency_overrides.pop(require_authenticated_session, None)
    app.dependency_overrides[get_auth_store] = StubAuthStore
    client.cookies.set(management_runtime_service._settings.session_cookie_name, OWNER_SESSION)
    yield management_runtime_service
    client.cookies.clear()
    app.dependency_overrides.pop(get_auth_store, None)


@pytest.mark.parametrize("legacy_key_configured", [False, True])
def test_owner_model_create_reaches_business_validation_without_management_bearer(
    publication_api: InMemoryRepository, owner_cookie_management_api: ModelRuntimeService,
    monkeypatch: pytest.MonkeyPatch, legacy_key_configured: bool,
) -> None:
    if legacy_key_configured:
        monkeypatch.setenv("MANAGEMENT_API_KEY", "unit-retired-management-key")
    else:
        monkeypatch.delenv("MANAGEMENT_API_KEY", raising=False)
    owner_cookie_management_api._settings = Settings(
        production=True,
        credential_encryption_key=owner_cookie_management_api._settings.credential_encryption_key,
    )
    signed_in = client.get("/api/v1/auth/me")
    assert signed_in.status_code == 200 and signed_in.json()["role"] == "owner"
    assert client.get("/api/v1/model-management").status_code == 200
    original = deepcopy(publication_api.models)
    model = publication_api.models[0]
    response = client.post(
        "/api/v1/model-management/models",
        headers={"Origin": "http://testserver"},
        json={
            "provider_id": str(model["provider_id"]), "runtime_id": str(model["runtime_id"]),
            "model_key": "unit-owner-decision", "display_name": "Unit Owner Decision",
            "capabilities": ["decision"], "allowed_roles": ["owner"],
        },
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "Publish Decision models through the control plane"
    assert publication_api.models == original


def test_owner_cookie_can_create_and_update_model_without_management_key(
    publication_api: InMemoryRepository, owner_cookie_management_api: ModelRuntimeService,
) -> None:
    del owner_cookie_management_api
    model = next(item for item in publication_api.models if item["model_key"] == "gpt-5.6-luna")
    payload = model_write_payload(model)
    payload.update(
        model_key="unit-owner-created", display_name="Unit Owner Created", is_default=False,
    )
    before = len(publication_api.models)
    created = client.post(
        "/api/v1/model-management/models", headers={"Origin": "http://testserver"}, json=payload,
    )
    assert created.status_code == 200
    assert len(publication_api.models) == before + 1
    saved = next(
        item for item in publication_api.models if item["model_key"] == "unit-owner-created"
    )
    payload["model_key"] = "unit-owner-updated"
    updated = client.put(
        f"/api/v1/model-management/models/{saved['id']}",
        headers={"Origin": "http://testserver"}, json=payload,
    )
    assert updated.status_code == 200 and saved["model_key"] == "unit-owner-updated"
    assert len(publication_api.models) == before + 1


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/v1/model-management/models"),
    ("PUT", "/api/v1/model-management/models/00000000-0000-0000-0000-000000000001"),
    ("POST", "/api/v1/model-management/gateways"),
    ("PUT", "/api/v1/model-management/gateways/00000000-0000-0000-0000-000000000001"),
    ("POST", "/api/v1/model-management/providers"),
    ("PUT", "/api/v1/model-management/providers/00000000-0000-0000-0000-000000000001"),
    ("POST", "/api/v1/model-management/runtimes"),
    ("PUT", "/api/v1/model-management/runtimes/00000000-0000-0000-0000-000000000001"),
    ("POST", "/api/v1/model-management/connections"),
    ("POST", "/api/v1/model-management/price-sync"),
    ("POST", "/api/v1/traffic/plan"),
    ("POST", "/api/v1/traffic/execute"),
])
@pytest.mark.parametrize("access", ["anonymous", "member", "foreign-origin"])
def test_management_writes_keep_owner_cookie_and_origin_guards(
    publication_api: InMemoryRepository, owner_cookie_management_api: ModelRuntimeService,
    method: str, path: str, access: str,
) -> None:
    original = deepcopy(publication_api.registry())
    if access == "anonymous":
        client.cookies.clear()
    elif access == "member":
        client.cookies.set(
            owner_cookie_management_api._settings.session_cookie_name, MEMBER_SESSION,
        )
    origin = "https://foreign.example.test" if access == "foreign-origin" else "http://testserver"
    response = client.request(
        method, path, headers={"Origin": origin, "X-Hive-Role": "owner"}, json={},
    )
    assert response.status_code == (401 if access == "anonymous" else 403)
    assert publication_api.registry() == original


@pytest.mark.parametrize("minimal", [False, True])
def test_gateway_name_save_is_name_only_and_does_not_read_after_write(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
    minimal: bool,
) -> None:
    gateway = publication_api.gateways[0]
    original = deepcopy(gateway)
    path = f"/api/v1/model-management/gateways/{gateway['id']}/name"
    headers = {"Prefer": "return=minimal"} if minimal else {}
    snapshot = management_runtime_service.registry()
    with patch.object(management_runtime_service, "registry", side_effect=(
        AssertionError("No inventory read is allowed") if minimal
        else [snapshot, AssertionError("No inventory read after write")]
    )) as read:
        response = client.patch(path, json={"name": "  Finance Gateway  "}, headers=headers)
    assert response.status_code == (204 if minimal else 200)
    assert read.call_count == (0 if minimal else 1)
    assert gateway["name"] == "Finance Gateway"
    assert {key: value for key, value in gateway.items() if key not in {"name", "updated_at"}} == {
        key: value for key, value in original.items() if key not in {"name", "updated_at"}
    }
    if minimal:
        assert not response.content and response.headers["Preference-Applied"] == "return=minimal"
    else:
        registry = response.json()
        assert registry["gateway_name_edit_supported"] is True
        assert next(item for item in registry["gateways"] if item["id"] == str(gateway["id"]))[
            "name"
        ] == "Finance Gateway"
        assert all(runtime["gateway_name"] == "Finance Gateway" for runtime in registry["runtimes"]
                   if runtime["gateway_profile_id"] == str(gateway["id"]))


@pytest.mark.parametrize("payload", [
    {"name": "   "}, {"name": "x" * 121}, {"name": "New", "enabled": False},
    {"name": "New", "credential": "never-accepted"},
])
def test_gateway_name_rejects_extra_fields_and_invalid_names(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
    payload: dict[str, object],
) -> None:
    del management_runtime_service
    original = deepcopy(publication_api.gateways)
    path = f"/api/v1/model-management/gateways/{original[0]['id']}/name"
    response = client.patch(path, json=payload, headers={"Prefer": "return=minimal"})
    assert response.status_code == 422
    assert publication_api.gateways == original
    assert "never-accepted" not in response.text


@pytest.mark.parametrize("access", ["anonymous", "member", "foreign-origin"])
def test_gateway_name_preserves_session_owner_and_origin_guards(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
    access: str,
) -> None:
    del management_runtime_service
    original = deepcopy(publication_api.gateways)
    owner = app.dependency_overrides[require_authenticated_session]()

    def identity() -> SessionIdentity:
        if access == "anonymous":
            raise HTTPException(status_code=401, detail="Sign in required")
        return SessionIdentity(
            id=owner.id, email=owner.email, name=owner.name,
            role="member" if access == "member" else "owner", method=owner.method,
            session_expires_at=owner.session_expires_at,
        )

    with patch.dict(app.dependency_overrides, {require_authenticated_session: identity}):
        response = client.patch(
            f"/api/v1/model-management/gateways/{original[0]['id']}/name",
            json={"name": "Not saved"},
            headers=(
                {"Origin": "https://foreign.example.test"} if access == "foreign-origin" else {}
            ),
        )
    assert response.status_code == (401 if access == "anonymous" else 403)
    assert publication_api.gateways == original


def test_gateway_name_missing_record_returns_404_without_management_key(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    original = deepcopy(publication_api.gateways)
    response = client.patch(
        f"/api/v1/model-management/gateways/{UUID(int=900)}/name",
        json={"name": "Missing"}, headers={"Prefer": "return=minimal"},
    )
    assert response.status_code == 404
    assert publication_api.gateways == original


@pytest.mark.parametrize("minimal", [False, True])
def test_gateway_name_rejects_duplicate_display_names_without_writing(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
    minimal: bool,
) -> None:
    del management_runtime_service
    gateway = publication_api.gateways[0]
    publication_api.gateways.append({**gateway, "id": UUID(int=901), "name": "Existing gateway"})
    original = deepcopy(publication_api.gateways)
    response = client.patch(
        f"/api/v1/model-management/gateways/{gateway['id']}/name",
        json={"name": "Existing gateway"},
        headers={"Prefer": "return=minimal"} if minimal else {},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "Gateway display name is already in use"
    assert publication_api.gateways == original


def test_default_backend_advertises_and_accepts_image_models(
    publication_api: InMemoryRepository, management_runtime_service: ModelRuntimeService,
) -> None:
    registry = client.get("/api/v1/model-management")
    assert registry.status_code == 200
    assert registry.json()["image_generation_supported"] is True
    assert registry.json()["image_configuration_schema_version"] == 4
    payload = image_publication(publication_api).model_dump(mode="json")
    payload["model"].pop("image_configuration")
    response = client.post("/api/v1/model-management/publications", json=payload)
    assert response.status_code == 202
    assert len(publication_api.gateway_publications) == 1
    profile = publication_api.gateway_publications[0]["desired_spec"]["bindings"][-1][
        "model"
    ]["image_profile"]
    assert profile["version"] == 4


def bedrock_publication(gateway_id: str) -> dict[str, object]:
    return {
        "gateway_profile_id": gateway_id,
        "provider": {
            "template": "amazon_bedrock",
        },
        "runtime": {
            "bedrock_runtime_url": "https://bedrock-runtime.ap-southeast-2.amazonaws.com",
            "api_key": "test-only-bedrock-api-key",
        },
        "model": {
            "model_key": "claude-sonnet-4-6-bedrock",
            "display_name": "Claude Sonnet 4.6 - Amazon Bedrock",
            "upstream_model_id": "au.anthropic.claude-sonnet-4-6",
        },
    }


def foundry_publication(gateway_id: str) -> dict[str, object]:
    return {
        "gateway_profile_id": gateway_id,
        "provider": {"template": "microsoft_foundry"},
        "runtime": {
            "foundry_project_endpoint": (
                "https://contoso-ai.services.ai.azure.com/api/projects/finops"
            ),
        },
        "model": {
            "deployment_name": "gpt-5-mini-deployment",
        },
    }


def gateway_id(repository: InMemoryRepository) -> str:
    return str(
        next(
            gateway["id"]
            for gateway in repository.gateways
            if gateway["implementation"] == "apim"
        )
    )


def foundry_provider_id(repository: InMemoryRepository) -> str:
    return str(
        next(
            provider["id"]
            for provider in repository.providers
            if provider["brand_key"] == "microsoft_foundry"
        )
    )


def test_databricks_connection_api_creates_metadata_without_model_publication(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    model_count = len(publication_api.models)
    response = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"template": "azure_databricks"},
            "databricks_workspace_url": "https://adb-unit.1.azuredatabricks.net",
            "auth_mode": "managed_identity",
        },
    )
    assert response.status_code == 200
    registry = response.json()
    assert registry["databricks_connections_supported"] is True
    runtime = next(row for row in registry["runtimes"] if row["config"].get("workspace_url"))
    assert runtime["config"]["authorization"]["role_name"] == "CAN_QUERY"
    assert len(publication_api.models) == model_count
    assert publication_api.gateway_publications == []


@pytest.mark.parametrize(("origin", "workspace", "expected_status"), (
    ("http://localhost:5173", "https://adb-unit.1.azuredatabricks.net", 404),
    ("https://other.example", "https://adb-unit.1.azuredatabricks.net", 403),
    ("http://localhost:5173", "https://adb-unit.1.azuredatabricks.net/path", 422),
))
def test_databricks_adoption_api_validates_target_and_origin(
    publication_api: InMemoryRepository, origin: str, workspace: str, expected_status: int,
) -> None:
    response = client.post(
        f"/api/v1/model-management/connections/{UUID(int=99)}/adopt",
        headers={"Origin": origin}, json={"workspace_url": workspace},
    )
    assert response.status_code == expected_status
    assert not publication_api.gateway_publications


@pytest.mark.parametrize("case", ("mixed-credentials", "secret-type", "secret-length"))
def test_oauth_validation_errors_never_return_credential_input(
    publication_api: InMemoryRepository, case: str,
) -> None:
    secret = "unit-validation-oauth-secret"
    payload = bedrock_publication(gateway_id(publication_api))
    runtime: dict[str, object] = {
        "existing_id": str(publication_api.runtimes[0]["id"]), "oauth_client_secret": secret,
    }
    if case == "mixed-credentials":
        runtime["api_key"] = secret
    elif case == "secret-type":
        runtime["oauth_client_secret"] = {"credential": secret}
    else:
        runtime["oauth_client_secret"] = secret * 200
    payload["runtime"] = runtime
    response = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"}, json=payload,
    )
    assert response.status_code == 422
    assert secret not in response.text
    assert not publication_api.gateway_publications


def test_publication_validation_errors_are_conflicts_without_stored_values(
    publication_api: InMemoryRepository,
) -> None:
    # D35: a stored model that failed validation surfaced as HTTP 500.
    with pytest.raises(ValidationError) as invalid:
        ModelTarget.model_validate({
            "model_key": "unit", "display_name": "Unit", "upstream_model_id": "stored-upstream",
            "context_price_rule": {"short_context_max_tokens": 270001},
        })
    service = app.dependency_overrides[control_plane_service]()
    gateway = gateway_id(publication_api)
    with (
        patch.object(service, "publish", side_effect=invalid.value),
        patch.object(service, "publish_multi_target", side_effect=ValueError(
            "Context pricing requires distinct tier references",
        )),
    ):
        single = client.post(
            "/api/v1/model-management/publications",
            headers={"Origin": "http://localhost:5173"}, json=bedrock_publication(gateway),
        )
        multi = client.post(
            "/api/v1/model-management/rollouts",
            headers={"Origin": "http://localhost:5173"},
            json={"children": [
                {"publication": bedrock_publication(gateway)},
                {"publication": bedrock_publication(str(UUID(int=92)))},
            ]},
        )
    assert single.status_code == 409
    assert single.json()["detail"] == (
        "A custom context rule requires both short and long catalog tiers"
    )
    assert "stored-upstream" not in single.text
    assert multi.status_code == 409
    assert multi.json()["detail"] == "Context pricing requires distinct tier references"


def test_publication_endpoints_report_missing_resources_as_not_found(
    publication_api: InMemoryRepository,
) -> None:
    service = app.dependency_overrides[control_plane_service]()
    gateway = gateway_id(publication_api)
    missing = ControlPlaneNotFoundError("APIM target not found")
    with (
        patch.object(service, "publish", side_effect=missing),
        patch.object(service, "publish_multi_target", side_effect=missing),
    ):
        single = client.post(
            "/api/v1/model-management/publications",
            headers={"Origin": "http://localhost:5173"}, json=bedrock_publication(gateway),
        )
        multi = client.post(
            "/api/v1/model-management/rollouts",
            headers={"Origin": "http://localhost:5173"},
            json={"children": [
                {"publication": bedrock_publication(gateway)},
                {"publication": bedrock_publication(str(UUID(int=92)))},
            ]},
        )
    assert single.status_code == 404
    assert multi.status_code == 404
    assert single.json()["detail"] == multi.json()["detail"] == "APIM target not found"


def test_gateway_release_reads_are_available_to_members(
    publication_api: InMemoryRepository,
) -> None:
    queued = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json=bedrock_publication(gateway_id(publication_api)),
    )
    assert queued.status_code == 202
    release_id = queued.json()["publication"]["id"]
    member = SessionIdentity(
        id="member-id",
        email="member@contoso.com",
        name="Member",
        role="member",
        method="password",
        session_expires_at=datetime(2026, 8, 17, tzinfo=UTC),
    )
    app.dependency_overrides[require_authenticated_session] = lambda: member

    listing = client.get("/api/v1/model-management/releases")
    detail = client.get(f"/api/v1/model-management/releases/{release_id}")
    diff = client.get(f"/api/v1/model-management/releases/{release_id}/diff")
    integrity = client.get(
        f"/api/v1/model-management/releases/{release_id}/integrity"
    )

    assert listing.status_code == 200
    assert listing.json()["items"][0]["role"] == "in_progress"
    assert detail.status_code == 200
    assert detail.json()["id"] == release_id
    assert diff.status_code == 200
    assert diff.json()["release_id"] == release_id
    assert integrity.status_code == 200
    assert integrity.json()["dependencies"]["live_status"] == "not_checked"
    assert integrity.json()["rollback_eligible"] is False


def test_gateway_release_reads_require_authentication(
    publication_api: InMemoryRepository,
) -> None:
    del publication_api
    def reject_session() -> None:
        raise HTTPException(status_code=401, detail="Authentication required")

    app.dependency_overrides[require_authenticated_session] = reject_session

    response = client.get("/api/v1/model-management/releases")

    assert response.status_code == 401


def test_gateway_release_mutations_are_owner_only_and_audited(
    publication_api: InMemoryRepository,
) -> None:
    queued = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json=bedrock_publication(gateway_id(publication_api)),
    )
    assert queued.status_code == 202
    release_id = queued.json()["publication"]["id"]
    member = SessionIdentity(
        id="member-id",
        email="member@contoso.com",
        name="Member",
        role="member",
        method="password",
        session_expires_at=datetime(2026, 8, 17, tzinfo=UTC),
    )
    app.dependency_overrides[require_authenticated_session] = lambda: member

    assert client.put(
        f"/api/v1/model-management/releases/{release_id}/protection",
        headers={"Origin": "http://localhost:5173"},
        json={"pinned": True},
    ).status_code == 403
    assert client.post(
        f"/api/v1/model-management/releases/{release_id}/integrity-checks",
        headers={"Origin": "http://localhost:5173"},
    ).status_code == 403
    assert client.post(
        f"/api/v1/model-management/releases/{release_id}/rollback",
        headers={"Origin": "http://localhost:5173"},
        json={"confirmation_sha256": "a" * 64},
    ).status_code == 403
    assert client.post(
        f"/api/v1/model-management/gateways/{gateway_id(publication_api)}/gc-plans",
        headers={"Origin": "http://localhost:5173"},
    ).status_code == 403

    owner = SessionIdentity(
        id="owner-id",
        email="owner@contoso.com",
        name="Owner",
        role="owner",
        method="password",
        session_expires_at=datetime(2026, 8, 17, tzinfo=UTC),
    )
    app.dependency_overrides[require_authenticated_session] = lambda: owner
    protected = client.put(
        f"/api/v1/model-management/releases/{release_id}/protection",
        headers={"Origin": "http://localhost:5173"},
        json={"pinned": True},
    )
    assert protected.status_code == 200
    assert protected.json()["pinned"] is True
    detail = client.get(f"/api/v1/model-management/releases/{release_id}")
    assert detail.status_code == 200
    assert detail.json()["pinned"] is True
    assert detail.json()["protection_audit"][-1]["actor"] == "owner@contoso.com"

    accepted = client.post(
        f"/api/v1/model-management/releases/{release_id}/integrity-checks",
        headers={"Origin": "http://localhost:5173"},
    )
    assert accepted.status_code == 202
    operation_id = accepted.json()["operation"]["id"]
    app.dependency_overrides[require_authenticated_session] = lambda: member
    operation = client.get(
        f"/api/v1/model-management/release-operations/{operation_id}"
    )
    assert operation.status_code == 200
    assert operation.json()["status"] == "queued"

    app.dependency_overrides[require_authenticated_session] = lambda: owner
    removed = client.delete(
        f"/api/v1/model-management/releases/{release_id}/protection",
        headers={"Origin": "http://localhost:5173"},
    )
    assert removed.status_code == 204
    detail = client.get(f"/api/v1/model-management/releases/{release_id}")
    assert detail.json()["pinned"] is False
    assert detail.json()["protection_audit"][-1]["pinned"] is False


def test_release_operation_queueing_fails_fast_when_worker_is_disabled(
    publication_api: InMemoryRepository,
) -> None:
    cipher = CredentialCipher(Fernet.generate_key())
    enabled = GatewayControlPlaneService(publication_api, cipher, image_generation_enabled=True)
    publication = enabled.publish(
        GatewayPublicationCreate.model_validate(
            bedrock_publication(gateway_id(publication_api))
        ),
        "owner@contoso.com",
    )
    disabled = GatewayControlPlaneService(
        publication_api,
        cipher,
        release_worker_enabled=False,
    image_generation_enabled=True)
    app.dependency_overrides[control_plane_service] = lambda: disabled

    release_list = client.get("/api/v1/model-management/releases?limit=100")
    response = client.post(
        f"/api/v1/model-management/releases/{publication.id}/integrity-checks",
        headers={"Origin": "http://localhost:5173"},
    )

    assert release_list.status_code == 200
    assert release_list.json()["operations_enabled"] is False
    assert response.status_code == 503
    assert "worker is not enabled" in response.json()["detail"]
    assert publication_api.gateway_release_operations == []


def test_managed_identity_connection_does_not_create_a_model(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    before_models = list(publication_api.models)

    response = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": foundry_provider_id(publication_api)},
            "foundry_project_endpoint": (
                "https://connection-mi.services.ai.azure.com/api/projects/finops"
            ),
            "auth_mode": "managed_identity",
        },
    )

    assert response.status_code == 200
    assert publication_api.models == before_models
    runtime = next(
        item
        for item in response.json()["runtimes"]
        if item["name"] == "Microsoft Foundry connection-mi/finops via APIM"
    )
    assert runtime["config"]["project_endpoint"].endswith("/api/projects/finops")
    assert runtime["config"]["auth_strategy"] == "managed_identity"
    assert "inference_endpoint" not in runtime["config"]


def test_first_model_on_managed_identity_connection_uses_observer(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    connection = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": foundry_provider_id(publication_api)},
            "foundry_project_endpoint": (
                "https://connection-mi-model.services.ai.azure.com/api/projects/finance"
            ),
            "auth_mode": "managed_identity",
        },
    ).json()
    runtime = next(
        item
        for item in connection["runtimes"]
        if item["name"]
        == "Microsoft Foundry connection-mi-model/finance via APIM"
    )

    queued = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": foundry_provider_id(publication_api)},
            "runtime": {"existing_id": runtime["id"]},
            "model": {"deployment_name": "gpt-finance"},
        },
    )

    assert queued.status_code == 202
    publication = GatewayPublication.model_validate(
        publication_api.get_gateway_publication(
            UUID(queued.json()["publication"]["id"])
        )
    )
    compiled = ApimPolicyCompiler(
        usage_observer_url="https://observer.example.com",
        usage_observer_key_named_value="turnstile-envoy-adapter-key",
    ).compile(publication)
    assert compiled.backends[-1].url == (
        "https://observer.example.com/api/projects/finance"
    )
    assert dict(compiled.backends[-1].headers)["x-turnstile-upstream-host"] == (
        "connection-mi-model.services.ai.azure.com"
    )
    assert (
        '<authentication-managed-identity resource="https://ai.azure.com" '
        'output-token-variable-name="turnstileProviderAccessToken" '
        'ignore-error="false" />'
        in compiled.chat_completions_policy
    )
    assert 'context.Variables["turnstileProviderAccessToken"]' in (
        compiled.chat_completions_policy
    )


def test_connection_update_preserves_routing_identity(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    created = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": foundry_provider_id(publication_api)},
            "foundry_project_endpoint": (
                "https://edit-connection.services.ai.azure.com/api/projects/finops"
            ),
            "auth_mode": "managed_identity",
        },
    ).json()
    runtime = next(
        item
        for item in created["runtimes"]
        if item["config"].get("project_endpoint", "").endswith("/projects/finops")
    )
    identity = {
        "provider_id": runtime["provider_id"],
        "gateway_profile_id": runtime["gateway_profile_id"],
        "runtime_kind": runtime["runtime_kind"],
        "config": runtime["config"],
    }

    response = client.put(
        f"/api/v1/model-management/connections/{runtime['id']}",
        headers={"Origin": "http://localhost:5173"},
        json={"name": "Foundry Finance via APIM", "enabled": True, "is_default": False},
    )

    assert response.status_code == 200
    updated = next(item for item in response.json()["runtimes"] if item["id"] == runtime["id"])
    assert updated["name"] == "Foundry Finance via APIM"
    assert {key: updated[key] for key in identity} == identity


def test_connection_update_rejects_routing_fields(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    runtime = publication_api.runtimes[0]

    response = client.put(
        f"/api/v1/model-management/connections/{runtime['id']}",
        headers={"Origin": "http://localhost:5173"},
        json={
            "name": runtime["name"],
            "enabled": runtime["enabled"],
            "is_default": runtime["is_default"],
            "config": {"backend_url": "https://unpublished.example"},
        },
    )

    assert response.status_code == 422


def test_connection_metadata_update_keeps_existing_default_model(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    runtime = next(item for item in publication_api.runtimes if item["is_default"])
    model_defaults = {
        str(item["id"]): item["is_default"] for item in publication_api.models
    }

    response = client.put(
        f"/api/v1/model-management/connections/{runtime['id']}",
        headers={"Origin": "http://localhost:5173"},
        json={
            "name": f"{runtime['name']} updated",
            "enabled": runtime["enabled"],
            "is_default": True,
        },
    )

    assert response.status_code == 200
    assert {
        str(item["id"]): item["is_default"] for item in publication_api.models
    } == model_defaults


def test_first_connection_creates_the_foundry_provider_from_template(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    foundry_provider_ids = {
        provider["id"]
        for provider in publication_api.providers
        if provider["brand_key"] == "microsoft_foundry"
    }
    publication_api.models[:] = [
        model
        for model in publication_api.models
        if model["provider_id"] not in foundry_provider_ids
    ]
    publication_api.runtimes[:] = [
        runtime
        for runtime in publication_api.runtimes
        if runtime["provider_id"] not in foundry_provider_ids
    ]
    publication_api.providers[:] = [
        provider
        for provider in publication_api.providers
        if provider["id"] not in foundry_provider_ids
    ]

    response = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"template": "microsoft_foundry"},
            "foundry_project_endpoint": (
                "https://first-foundry.services.ai.azure.com/api/projects/first"
            ),
            "auth_mode": "managed_identity",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    provider = next(
        item
        for item in payload["providers"]
        if item["brand_key"] == "microsoft_foundry"
    )
    runtime = next(
        item
        for item in payload["runtimes"]
        if item["config"].get("project_endpoint", "").endswith(
            "/api/projects/first"
        )
    )
    assert runtime["provider_id"] == provider["id"]


def test_connection_template_reuses_an_existing_provider(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    provider_id = foundry_provider_id(publication_api)
    provider_count = len(publication_api.providers)

    response = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"template": "microsoft_foundry"},
            "foundry_project_endpoint": (
                "https://reuse-foundry.services.ai.azure.com/api/projects/reuse"
            ),
            "auth_mode": "managed_identity",
        },
    )

    assert response.status_code == 200
    assert len(publication_api.providers) == provider_count
    runtime = next(
        item
        for item in response.json()["runtimes"]
        if item["config"].get("project_endpoint", "").endswith("/api/projects/reuse")
    )
    assert runtime["provider_id"] == provider_id


def test_same_project_name_across_foundry_accounts_has_distinct_connections(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    for account in ("tenant-a-resource", "tenant-b-resource"):
        response = client.post(
            "/api/v1/model-management/connections",
            headers={"Origin": "http://localhost:5173"},
            json={
                "gateway_profile_id": gateway_id(publication_api),
                "provider": {"existing_id": foundry_provider_id(publication_api)},
                "foundry_project_endpoint": (
                    f"https://{account}.services.ai.azure.com/api/projects/shared"
                ),
                "auth_mode": "managed_identity",
            },
        )
        assert response.status_code == 200

    names = {
        runtime["name"]
        for runtime in publication_api.runtimes
        if str((runtime.get("config") or {}).get("project_endpoint", "")).endswith(
            "/api/projects/shared"
        )
    }
    assert names == {
        "Microsoft Foundry tenant-a-resource/shared via APIM",
        "Microsoft Foundry tenant-b-resource/shared via APIM",
    }


def test_repository_rejects_a_duplicate_foundry_project_connection(
    publication_api: InMemoryRepository,
) -> None:
    provider_id = UUID(foundry_provider_id(publication_api))
    gateway_profile_id = UUID(gateway_id(publication_api))
    runtime_values = {
        "gateway_profile_id": gateway_profile_id,
        "name": "Duplicate Foundry Project via APIM",
        "runtime_kind": "foundry",
        "enabled": True,
        "is_default": False,
        "brand_key": "microsoft_foundry",
        "allowed_roles": ["owner", "admin", "member"],
        "config": {
            "project_endpoint": (
                "https://repository-duplicate.services.ai.azure.com/api/projects/shared"
            )
        },
    }
    publication_api.create_connection(provider_id, None, runtime_values)

    with pytest.raises(ValueError, match="This connection already exists"):
        publication_api.create_connection(
            provider_id,
            None,
            {
                **runtime_values,
                "name": "Duplicate Foundry Project Again via APIM",
                "config": {
                    "project_endpoint": (
                        "https://repository-duplicate.services.ai.azure.com/"
                        "api/projects/shared/"
                    )
                },
            },
        )


def test_api_key_connection_defers_the_one_time_key_until_first_model(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    response = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": foundry_provider_id(publication_api)},
            "foundry_project_endpoint": (
                "https://connection-key.services.ai.azure.com/api/projects/external"
            ),
            "foundry_inference_endpoint": (
                "https://connection-key.openai.azure.com/openai/v1"
            ),
            "auth_mode": "api_key",
        },
    )

    assert response.status_code == 200
    runtime = next(
        item
        for item in response.json()["runtimes"]
        if item["name"] == "Microsoft Foundry connection-key/external via APIM"
    )
    assert runtime["config"]["auth_strategy"] == "named_value_api_key"
    assert runtime["config"]["credential_provisioned"] is False
    assert runtime["config"]["inference_endpoint"].endswith("/openai/v1")
    assert "credential_ciphertext" not in response.text


@pytest.mark.parametrize(
    "connection",
    [
        {
            "foundry_project_endpoint": (
                "https://field-matrix.services.ai.azure.com/api/projects/finops"
            ),
            "foundry_inference_endpoint": (
                "https://field-matrix.openai.azure.com/openai/v1"
            ),
            "auth_mode": "managed_identity",
        },
        {
            "foundry_project_endpoint": (
                "https://field-matrix.services.ai.azure.com/api/projects/finops"
            ),
            "auth_mode": "api_key",
        },
    ],
)
def test_connection_auth_mode_rejects_the_wrong_endpoint_shape(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
    connection: dict[str, object],
) -> None:
    del management_runtime_service
    response = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": foundry_provider_id(publication_api)},
            **connection,
        },
    )

    assert response.status_code == 422


def test_first_model_on_api_key_connection_requires_and_consumes_one_time_key(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    connection = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": foundry_provider_id(publication_api)},
            "foundry_project_endpoint": (
                "https://deferred-key.services.ai.azure.com/api/projects/external"
            ),
            "foundry_inference_endpoint": (
                "https://deferred-key.openai.azure.com/openai/v1"
            ),
            "auth_mode": "api_key",
        },
    ).json()
    runtime = next(
        item
        for item in connection["runtimes"]
        if item["name"] == "Microsoft Foundry deferred-key/external via APIM"
    )
    payload = {
        "gateway_profile_id": gateway_id(publication_api),
        "provider": {"existing_id": foundry_provider_id(publication_api)},
        "runtime": {"existing_id": runtime["id"]},
        "model": {"deployment_name": "gpt-5-external"},
    }

    missing = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json=payload,
    )
    payload["runtime"] = {
        "existing_id": runtime["id"],
        "api_key": "first-model-one-time-key",
    }
    queued = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json=payload,
    )

    assert missing.status_code == 409
    assert queued.status_code == 202
    assert "first-model-one-time-key" not in queued.text
    publication_id = queued.json()["publication"]["id"]
    assert publication_api.gateway_publication_secrets[UUID(publication_id)]
    publication = GatewayPublication.model_validate(
        publication_api.get_gateway_publication(UUID(publication_id))
    )
    compiled = ApimPolicyCompiler(
        usage_observer_url="https://observer.example.com",
        usage_observer_key_named_value="turnstile-envoy-adapter-key",
    ).compile(publication)
    assert compiled.backends[-1].url == "https://observer.example.com"
    assert dict(compiled.backends[-1].headers) == {
        "x-adapter-key": "{{turnstile-envoy-adapter-key}}",
        "x-turnstile-upstream-host": "deferred-key.openai.azure.com",
    }
    assert '<set-header name="api-key" exists-action="override">' in (
        compiled.chat_completions_policy
    )
    assert 'template="/openai/v1/chat/completions"' in compiled.chat_completions_policy
    activate(publication_api, publication_id)
    activated = next(
        item for item in publication_api.runtimes if str(item["id"]) == runtime["id"]
    )
    assert activated["config"]["credential_provisioned"] is True


def test_connection_with_models_cannot_be_deleted(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    provider_id = foundry_provider_id(publication_api)
    created = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": provider_id},
            "foundry_project_endpoint": (
                "https://delete-guard.services.ai.azure.com/api/projects/guarded"
            ),
            "auth_mode": "managed_identity",
        },
    ).json()
    runtime = next(
        item for item in created["runtimes"]
        if item["name"] == "Microsoft Foundry delete-guard/guarded via APIM"
    )
    publication_api.create_registry_item(
        "model",
        {
            "provider_id": UUID(provider_id),
            "runtime_id": UUID(runtime["id"]),
            "model_key": "guarded-model",
            "display_name": "Guarded model",
            "family_key": "generic",
            "upstream_model_id": "guarded-model",
            "assignment_required": True,
            "enabled": True,
            "is_default": False,
            "capabilities": ["chat"],
            "context_window": None,
            "input_cost_per_million": None,
            "output_cost_per_million": None,
            "cached_cost_per_million": None,
            "cache_write_cost_per_million": None,
            "allowed_roles": ["owner", "admin", "member"],
        },
    )

    response = client.delete(
        f"/api/v1/model-management/connections/{runtime['id']}",
        headers={"Origin": "http://localhost:5173"},
    )

    assert response.status_code == 409
    assert "Remove every model" in response.json()["detail"]
    assert any(str(item["id"]) == runtime["id"] for item in publication_api.runtimes)


def test_zero_model_managed_connection_can_be_deleted(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    provider_id = foundry_provider_id(publication_api)
    created = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": provider_id},
            "foundry_project_endpoint": (
                "https://delete-connection.services.ai.azure.com/api/projects/cleanup"
            ),
            "auth_mode": "managed_identity",
        },
    )
    runtime = next(
        item
        for item in created.json()["runtimes"]
        if item["name"] == "Microsoft Foundry delete-connection/cleanup via APIM"
    )

    deleted = client.delete(
        f"/api/v1/model-management/connections/{runtime['id']}",
        headers={"Origin": "http://localhost:5173"},
    )

    assert deleted.status_code == 200
    assert all(item["id"] != runtime["id"] for item in deleted.json()["runtimes"])
    assert any(item["id"] == provider_id for item in deleted.json()["providers"])


def test_unused_non_default_gateway_can_be_deleted(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del publication_api, management_runtime_service
    created = client.post(
        "/api/v1/model-management/gateways",
        headers={
            "Origin": "http://localhost:5173",
        },
        json={
            "name": "Unused APIM gateway",
            "implementation": "apim",
            "base_url": "https://unused.example.test/api",
            "auth_type": "none",
            "enabled": True,
            "is_default": False,
            "config": {},
        },
    )
    gateway = next(
        item for item in created.json()["gateways"] if item["name"] == "Unused APIM gateway"
    )

    deleted = client.delete(
        f"/api/v1/model-management/gateways/{gateway['id']}",
        headers={"Origin": "http://localhost:5173"},
    )

    assert deleted.status_code == 200
    assert all(item["id"] != gateway["id"] for item in deleted.json()["gateways"])


def test_gateway_with_runtime_cannot_be_deleted(publication_api: InMemoryRepository) -> None:
    gateway_id = next(
        item["id"] for item in publication_api.gateways if item["is_default"]
    )

    response = client.delete(
        f"/api/v1/model-management/gateways/{gateway_id}",
        headers={"Origin": "http://localhost:5173"},
    )

    assert response.status_code == 409
    assert "default gateway" in response.json()["detail"]


def test_recreated_api_key_connection_gets_a_new_named_value(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    payload = {
        "gateway_profile_id": gateway_id(publication_api),
        "provider": {"existing_id": foundry_provider_id(publication_api)},
        "foundry_project_endpoint": (
            "https://recreate-connection.services.ai.azure.com/api/projects/cleanup"
        ),
        "foundry_inference_endpoint": (
            "https://recreate-connection.openai.azure.com/openai/v1"
        ),
        "auth_mode": "api_key",
    }
    first = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json=payload,
    ).json()
    first_runtime = next(
        item
        for item in first["runtimes"]
        if item["name"] == "Microsoft Foundry recreate-connection/cleanup via APIM"
    )

    deleted = client.delete(
        f"/api/v1/model-management/connections/{first_runtime['id']}",
        headers={"Origin": "http://localhost:5173"},
    )
    assert deleted.status_code == 200

    second = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json=payload,
    ).json()
    second_runtime = next(
        item
        for item in second["runtimes"]
        if item["name"] == "Microsoft Foundry recreate-connection/cleanup via APIM"
    )

    assert (
        second_runtime["config"]["named_value_name"]
        != first_runtime["config"]["named_value_name"]
    )


def model_write_payload(model: dict[str, object]) -> dict[str, object]:
    fields = (
        "provider_id",
        "runtime_id",
        "model_key",
        "display_name",
        "family_key",
        "upstream_model_id",
        "assignment_required",
        "enabled",
        "is_default",
        "capabilities",
        "context_window",
        "input_cost_per_million",
        "output_cost_per_million",
        "cached_cost_per_million",
        "cache_write_cost_per_million",
        "allowed_roles",
    )
    return {
        field: str(model[field]) if isinstance(model[field], UUID) else model[field]
        for field in fields
    }


def queue_model(repository: InMemoryRepository) -> dict[str, object]:
    response = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json=bedrock_publication(gateway_id(repository)),
    )
    assert response.status_code == 202
    return cast(dict[str, object], response.json()["publication"])


def activate(repository: InMemoryRepository, publication_id: str) -> None:
    item_id = UUID(publication_id)
    current = "queued"
    for status in (
        "validating",
        "provisioning",
        "building_revision",
        "verifying",
        "promoting",
    ):
        assert transition_publication(repository, item_id, current, status, {}, "worker")
        current = status
    activate_publication(repository, item_id, "worker")


def test_pool_read_apis_require_session_and_candidate_owner(
    publication_api: InMemoryRepository,
) -> None:
    model = next(item for item in publication_api.models if item["enabled"])
    path = f"/api/v1/model-management/models/{model['id']}/backend-pool/candidates"
    before = deepcopy(publication_api.models)
    assert client.get("/api/v1/model-management/backend-pools").json() == []

    def denied_session() -> None:
        raise HTTPException(status_code=401, detail="Authentication required")

    app.dependency_overrides[require_authenticated_session] = denied_session
    assert client.get("/api/v1/model-management/backend-pools").status_code == 401
    assert client.get(path).status_code == 401
    app.dependency_overrides[require_authenticated_session] = lambda: SessionIdentity(
        id="member", email="member@contoso.com", name="Member", role="member",
        method="password", session_expires_at=datetime(2026, 8, 17, tzinfo=UTC),
    )

    def denied_owner() -> None:
        raise HTTPException(status_code=403, detail="Owner access required")

    app.dependency_overrides[require_publication_owner] = denied_owner
    assert client.get(path).status_code == 403
    assert publication_api.models == before
    assert publication_api.gateway_publications == []


@pytest.mark.parametrize("affinity", (False, True))
def test_model_backend_pool_configuration_and_removal_are_publications(
    publication_api: InMemoryRepository,
    affinity: bool,
) -> None:
    assert client.get("/api/v1/model-management").json()[
        "backend_pool_session_affinity_supported"
    ] is True
    provider = next(
        item
        for item in publication_api.providers
        if item["brand_key"] == "microsoft_foundry"
    )
    primary = next(
        item
        for item in publication_api.runtimes
        if item["provider_id"] == provider["id"]
    )
    primary_url = "https://pool-primary.services.ai.azure.com/api/projects/main"
    primary["config"].update(
        control_plane_managed=True,
        project_endpoint=primary_url,
        backend_url=primary_url,
        backend_path="/openai/v1/chat/completions",
        api_format="openai_chat",
        auth_strategy="managed_identity",
        managed_identity_resource="https://ai.azure.com",
        streaming_mode="native",
    )
    queued = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": str(provider["id"])},
            "runtime": {"existing_id": str(primary["id"])},
            "model": {"deployment_name": "gpt-5.6-native-pool"},
        },
    )
    assert queued.status_code == 202
    publication_id = queued.json()["publication"]["id"]
    activate(publication_api, publication_id)
    model = next(
        item
        for item in publication_api.models
        if str(item.get("publication_id")) == publication_id
    )
    secondary_id = UUID("30000000-0000-4000-8000-000000000099")
    secondary_url = (
        "https://pool-secondary.services.ai.azure.com/api/projects/main"
    )
    publication_api.runtimes.append(
        {
            **primary,
            "id": secondary_id,
            "name": "Secondary Foundry pool runtime",
            "config": {
                **primary["config"],
                "project_endpoint": secondary_url,
                "backend_url": secondary_url,
                "auth_strategy": "named_value_api_key",
                "named_value_name": "secondary-foundry-key",
                "managed_identity_resource": None,
                "credential_provisioned": True,
            },
        }
    )
    publication_api.models.append(
        {
            **model,
            "id": UUID("40000000-0000-4000-8000-000000000099"),
            "runtime_id": secondary_id,
            "model_key": "gpt-5.6-native-pool-secondary",
        }
    )
    write: dict[str, object] = {
        "session_affinity": affinity,
        "members": [
            {"runtime_id": str(primary["id"]), "priority": 0, "weight": 3},
            {"runtime_id": str(secondary_id), "priority": 0, "weight": 1},
        ],
        "rate_limit": {
            "max_attempts_per_request": 2,
            "retry_interval_seconds": 1,
            "first_fast_retry": True,
            "circuit_breaker": {
                "failure_count": 1,
                "interval_seconds": 60,
                "trip_duration_seconds": 60,
                "accept_retry_after": True,
            },
        },
    }

    unsafe_rate_limit = dict(cast(dict[str, object], write["rate_limit"]))
    unsafe_rate_limit["max_attempts_per_request"] = 3
    unsafe_write = dict(write)
    unsafe_write["rate_limit"] = unsafe_rate_limit
    unsafe = client.put(
        f"/api/v1/model-management/models/{model['id']}/backend-pool",
        headers={"Origin": "http://localhost:5173"},
        json=unsafe_write,
    )
    assert unsafe.status_code == 422

    configured = client.put(
        f"/api/v1/model-management/models/{model['id']}/backend-pool",
        headers={"Origin": "http://localhost:5173"},
        json=write,
    )

    assert configured.status_code == 202
    configured_id = configured.json()["publication"]["id"]
    publication = GatewayPublication.model_validate(
        publication_api.get_gateway_publication(UUID(configured_id))
    )
    assert publication.publication_kind.value == "route_reconcile"
    binding = next(
        item
        for item in publication.desired_spec.bindings
        if item.model.model_key == model["model_key"]
    )
    pool = binding.runtime_config["apim_backend_pool"]
    assert isinstance(pool, dict)
    assert "session_affinity" not in pool
    if affinity:
        assert binding.runtime_config["apim_backend_pool_session_affinity"] is True
    else:
        assert "apim_backend_pool_session_affinity" not in binding.runtime_config
    assert [item["weight"] for item in pool["members"]] == [3, 1]
    assert [item["auth_strategy"] for item in pool["members"]] == [
        "managed_identity",
        "named_value_api_key",
    ]
    compiled = ApimPolicyCompiler().compile(publication)
    assert any(item.__class__.__name__ == "BackendPoolResource" for item in compiled.backends)
    assert any(
        dict(item.headers).get("api-key") == "{{secondary-foundry-key}}"
        for item in compiled.backends
    )
    activate(publication_api, configured_id)
    effective_pool = client.get(
        f"/api/v1/model-management/models/{model['id']}/backend-pool"
    )
    assert effective_pool.status_code == 200
    assert effective_pool.json()["session_affinity"] is affinity
    assert [item["runtime_id"] for item in effective_pool.json()["members"]] == [
        str(primary["id"]),
        str(secondary_id),
    ]
    assert effective_pool.json()["rate_limit"] == {
        "max_attempts_per_request": 2,
        "retry_interval_seconds": 1,
        "first_fast_retry": True,
        "backend_timeout_seconds": 120,
        "circuit_breaker": {
            "failure_count": 1,
            "interval_seconds": 60,
            "trip_duration_seconds": 60,
            "accept_retry_after": True,
            "status_code_ranges": [
                {"minimum": 429, "maximum": 429},
                {"minimum": 408, "maximum": 408},
                {"minimum": 500, "maximum": 599},
            ],
            "error_reasons": ["BackendConnectionFailure", "Timeout"],
        },
    }

    member = SessionIdentity(
        id="member-id",
        email="member@contoso.com",
        name="Member",
        role="member",
        method="password",
        session_expires_at=datetime(2026, 8, 17, tzinfo=UTC),
    )

    def deny_publication_write() -> str:
        raise HTTPException(status_code=403, detail="Owner role is required")

    app.dependency_overrides[require_authenticated_session] = lambda: member
    app.dependency_overrides[require_publication_owner] = deny_publication_write
    member_read = client.get(
        f"/api/v1/model-management/models/{model['id']}/backend-pool"
    )
    member_write = client.put(
        f"/api/v1/model-management/models/{model['id']}/backend-pool",
        headers={"Origin": "http://localhost:5173"},
        json=write,
    )
    member_remove = client.delete(
        f"/api/v1/model-management/models/{model['id']}/backend-pool",
        headers={"Origin": "http://localhost:5173"},
    )
    assert member_read.status_code == 200
    assert member_write.status_code == 403
    assert member_remove.status_code == 403
    app.dependency_overrides[require_publication_owner] = (
        lambda: "owner@contoso.com"
    )

    removed = client.delete(
        f"/api/v1/model-management/models/{model['id']}/backend-pool",
        headers={"Origin": "http://localhost:5173"},
    )

    assert removed.status_code == 202
    removal = GatewayPublication.model_validate(
        publication_api.get_gateway_publication(
            UUID(removed.json()["publication"]["id"])
        )
    )
    removed_binding = next(
        item
        for item in removal.desired_spec.bindings
        if item.model.model_key == model["model_key"]
    )
    assert "apim_backend_pool" not in removed_binding.runtime_config
    assert "apim_backend_pool_session_affinity" not in removed_binding.runtime_config


def test_model_backend_pool_rejects_incompatible_runtime_path(
    publication_api: InMemoryRepository,
) -> None:
    provider = next(
        item
        for item in publication_api.providers
        if item["brand_key"] == "microsoft_foundry"
    )
    model = next(
        item
        for item in publication_api.models
        if item["provider_id"] == provider["id"] and item["enabled"]
    )
    primary = next(
        item for item in publication_api.runtimes if item["id"] == model["runtime_id"]
    )
    primary_url = "https://path-primary.services.ai.azure.com/api/projects/main"
    primary["config"].update(
        control_plane_managed=True,
        project_endpoint=primary_url,
        backend_url=primary_url,
        backend_path="/openai/v1/chat/completions",
        api_format="openai_chat",
        auth_strategy="managed_identity",
        managed_identity_resource="https://ai.azure.com",
        streaming_mode="native",
    )
    effective = GatewayControlPlaneService(
        publication_api,
        apim_principal_id="00000000-0000-0000-0000-000000000705",
        image_generation_enabled=True,
    ).publish(
        GatewayPublicationCreate.model_validate(
            {
                "gateway_profile_id": gateway_id(publication_api),
                "provider": {"existing_id": str(provider["id"])},
                "runtime": {"existing_id": str(primary["id"])},
                "model": {"deployment_name": "gpt-5.6-path-check"},
            }
        ),
        "owner@contoso.com",
    )
    activate(publication_api, str(effective.id))
    target_model = next(
        item
        for item in publication_api.models
        if item.get("publication_id") == effective.id
    )
    primary = next(
        item
        for item in publication_api.runtimes
        if item["id"] == target_model["runtime_id"]
    )
    secondary_id = UUID("30000000-0000-4000-8000-000000000098")
    publication_api.runtimes.append(
        {
            **primary,
            "id": secondary_id,
            "name": "Incompatible pool runtime",
            "config": {
                **primary["config"],
                "backend_url": "https://incompatible.services.ai.azure.com",
                "backend_path": "/different/path",
            },
        }
    )
    publication_api.models.append(
        {
            **target_model,
            "id": UUID("40000000-0000-4000-8000-000000000098"),
            "runtime_id": secondary_id,
            "model_key": "gpt-5.6-path-check-secondary",
        }
    )

    response = client.put(
        f"/api/v1/model-management/models/{target_model['id']}/backend-pool",
        headers={"Origin": "http://localhost:5173"},
        json={
            "members": [
                {"runtime_id": str(primary["id"]), "priority": 0, "weight": 1},
                {"runtime_id": str(secondary_id), "priority": 0, "weight": 1},
            ],
            "rate_limit": {
                "max_attempts_per_request": 2,
                "retry_interval_seconds": 1,
                "first_fast_retry": True,
                "circuit_breaker": {
                    "failure_count": 1,
                    "interval_seconds": 60,
                    "trip_duration_seconds": 60,
                    "accept_retry_after": True,
                },
            },
        },
    )

    assert response.status_code == 409
    assert "protocol, path, and streaming" in response.text


def test_model_backend_pool_rejects_runtime_without_equivalent_deployment(
    publication_api: InMemoryRepository,
) -> None:
    provider = next(
        item
        for item in publication_api.providers
        if item["brand_key"] == "microsoft_foundry"
    )
    primary = next(
        item
        for item in publication_api.runtimes
        if item["provider_id"] == provider["id"]
    )
    primary_url = "https://pool-primary.services.ai.azure.com/api/projects/main"
    primary["config"].update(
        control_plane_managed=True,
        project_endpoint=primary_url,
        backend_url=primary_url,
        backend_path="/openai/v1/chat/completions",
        api_format="openai_chat",
        auth_strategy="managed_identity",
        managed_identity_resource="https://ai.azure.com",
        streaming_mode="native",
    )
    effective = GatewayControlPlaneService(
        publication_api,
        apim_principal_id="00000000-0000-0000-0000-000000000705",
        image_generation_enabled=True,
    ).publish(
        GatewayPublicationCreate.model_validate(
            {
                "gateway_profile_id": gateway_id(publication_api),
                "provider": {"existing_id": str(provider["id"])},
                "runtime": {"existing_id": str(primary["id"])},
                "model": {"deployment_name": "gpt-5.6-no-counterpart"},
            }
        ),
        "owner@contoso.com",
    )
    activate(publication_api, str(effective.id))
    target_model = next(
        item
        for item in publication_api.models
        if item.get("publication_id") == effective.id
    )
    secondary_id = UUID("30000000-0000-4000-8000-000000000097")
    publication_api.runtimes.append(
        {
            **primary,
            "id": secondary_id,
            "name": "Protocol-compatible runtime without deployment",
            "config": {
                **primary["config"],
                "backend_url": "https://empty-secondary.services.ai.azure.com",
            },
        }
    )

    response = client.put(
        f"/api/v1/model-management/models/{target_model['id']}/backend-pool",
        headers={"Origin": "http://localhost:5173"},
        json={
            "members": [
                {"runtime_id": str(primary["id"]), "priority": 0, "weight": 1},
                {"runtime_id": str(secondary_id), "priority": 1, "weight": 1},
            ],
            "rate_limit": {
                "max_attempts_per_request": 2,
                "retry_interval_seconds": 1,
                "first_fast_retry": True,
                "circuit_breaker": {
                    "failure_count": 1,
                    "interval_seconds": 60,
                    "trip_duration_seconds": 60,
                    "accept_retry_after": True,
                },
            },
        },
    )

    assert response.status_code == 409
    assert "enabled equivalent model deployment" in response.text


def test_publication_status_is_safe_and_does_not_materialize_draft(
    publication_api: InMemoryRepository,
) -> None:
    before = len(publication_api.models)
    publication = queue_model(publication_api)

    assert publication["status"] == "queued"
    assert publication["model_key"] == "claude-sonnet-4-6-bedrock"
    assert len(publication_api.models) == before
    assert not {
        "desired_spec",
        "resource_manifest",
        "policy_sha256",
        "apim_revision",
    }.intersection(publication)
    assert "test-only-bedrock-api-key" not in str(publication)


def test_route_reconcile_api_queues_same_model_set(
    publication_api: InMemoryRepository,
) -> None:
    initial = queue_model(publication_api)
    activate(publication_api, str(initial["id"]))
    model_keys_before = sorted(model["model_key"] for model in publication_api.models)

    response = client.post(
        f"/api/v1/model-management/gateways/{gateway_id(publication_api)}/reconcile",
        headers={"Origin": "http://localhost:5173"},
    )

    assert response.status_code == 202
    publication = response.json()["publication"]
    assert publication["publication_kind"] == "route_reconcile"
    assert publication["model_key"] == "all-models"
    assert sorted(model["model_key"] for model in publication_api.models) == model_keys_before


def test_foundry_authorization_handoff_is_safe_and_resumable(
    publication_api: InMemoryRepository,
) -> None:
    foundry_provider_ids = {
        item["id"]
        for item in publication_api.providers
        if item["brand_key"] == "microsoft_foundry"
    }
    publication_api.models = [
        item
        for item in publication_api.models
        if item["provider_id"] not in foundry_provider_ids
    ]
    publication_api.runtimes = [
        item
        for item in publication_api.runtimes
        if item["provider_id"] not in foundry_provider_ids
    ]
    publication_api.providers = [
        item
        for item in publication_api.providers
        if item["id"] not in foundry_provider_ids
    ]
    queued = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json=foundry_publication(gateway_id(publication_api)),
    )
    assert queued.status_code == 202
    publication_id = UUID(queued.json()["publication"]["id"])
    transition_publication(
        publication_api,
        publication_id,
        "queued",
        "awaiting_authorization",
        {
            "error_code": "provider_authorization_required",
            "error_message": "Provider authorization is required",
        },
        "worker",
    )

    waiting = client.get(
        f"/api/v1/model-management/publications/{publication_id}"
    )
    resumed = client.post(
        f"/api/v1/model-management/publications/{publication_id}/authorization/resume",
        headers={"Origin": "http://localhost:5173"},
    )

    assert waiting.status_code == 200
    assert waiting.json()["status"] == "awaiting_authorization"
    assert waiting.json()["authorization"] == {
        "kind": "azure_rbac",
        "principal_id": "00000000-0000-0000-0000-000000000705",
        "resource_endpoint": (
            "https://contoso-ai.services.ai.azure.com/"
        ),
        "role_id": "a97b65f3-24c7-4388-baec-2e87135dc908",
        "role_name": "Cognitive Services User",
    }
    assert "desired_spec" not in waiting.json()
    assert resumed.status_code == 200
    assert resumed.json()["id"] == str(publication_id)
    assert resumed.json()["status"] == "verifying"


def test_foundry_authorization_handoff_can_be_cancelled_before_promotion(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    foundry_provider_ids = {
        item["id"]
        for item in publication_api.providers
        if item["brand_key"] == "microsoft_foundry"
    }
    publication_api.models = [
        item
        for item in publication_api.models
        if item["provider_id"] not in foundry_provider_ids
    ]
    publication_api.runtimes = [
        item
        for item in publication_api.runtimes
        if item["provider_id"] not in foundry_provider_ids
    ]
    publication_api.providers = [
        item
        for item in publication_api.providers
        if item["id"] not in foundry_provider_ids
    ]
    connection = client.post(
        "/api/v1/model-management/connections",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"template": "microsoft_foundry"},
            "auth_mode": "managed_identity",
            "foundry_project_endpoint": (
                "https://contoso-ai.services.ai.azure.com/api/projects/finops"
            ),
        },
    )
    assert connection.status_code == 200
    runtime = next(
        item
        for item in connection.json()["runtimes"]
        if item["config"].get("project_endpoint")
        == "https://contoso-ai.services.ai.azure.com/api/projects/finops"
    )
    queued = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json={
            "gateway_profile_id": gateway_id(publication_api),
            "provider": {"existing_id": runtime["provider_id"]},
            "runtime": {"existing_id": runtime["id"]},
            "model": {"deployment_name": "gpt-5-mini-deployment"},
        },
    )
    assert queued.status_code == 202
    publication_id = UUID(queued.json()["publication"]["id"])
    transition_publication(
        publication_api,
        publication_id,
        "queued",
        "awaiting_authorization",
        {
            "error_code": "provider_authorization_required",
            "error_message": "Provider authorization is required",
        },
        "worker",
    )

    cancelled = client.delete(
        f"/api/v1/model-management/publications/{publication_id}",
        headers={"Origin": "http://localhost:5173"},
    )
    deleted_connection = client.delete(
        f"/api/v1/model-management/connections/{runtime['id']}",
        headers={"Origin": "http://localhost:5173"},
    )

    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "rolled_back"
    publication = publication_api.get_gateway_publication(publication_id)
    assert publication is not None
    assert publication["error_code"] == "cancelled_by_owner"
    assert deleted_connection.status_code == 200
    assert all(
        item["id"] != runtime["id"]
        for item in deleted_connection.json()["runtimes"]
    )


def test_unstarted_gateway_publication_can_be_cancelled(
    publication_api: InMemoryRepository,
) -> None:
    queued = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json=bedrock_publication(gateway_id(publication_api)),
    )
    assert queued.status_code == 202
    publication_id = UUID(queued.json()["publication"]["id"])

    cancelled = client.delete(
        f"/api/v1/model-management/publications/{publication_id}",
        headers={"Origin": "http://localhost:5173"},
    )

    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "rolled_back"
    assert cancelled.json()["attempt_count"] == 0
    assert cancelled.json()["started_at"] is None
    publication = publication_api.get_gateway_publication(publication_id)
    assert publication is not None
    assert publication["error_code"] == "cancelled_by_owner"
    assert publication["error_message"] == "Publication cancelled before processing"
    assert publication_api.gateway_publication_outbox[0]["status"] == "completed"
    assert publication_api.gateway_publication_audit[-1]["actor"] == (
        queued.json()["publication"]["created_by"]
    )


def test_publication_request_rejects_client_supplied_apim_metadata(
    publication_api: InMemoryRepository,
) -> None:
    payload = bedrock_publication(gateway_id(publication_api))
    runtime = payload["runtime"]
    assert isinstance(runtime, dict)
    runtime["named_value_name"] = "client-controlled-secret"

    response = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json=payload,
    )

    assert response.status_code == 422
    assert publication_api.gateway_publications == []


def test_failed_publication_retries_with_only_a_replacement_key(
    publication_api: InMemoryRepository,
) -> None:
    publication = queue_model(publication_api)
    publication_id = UUID(str(publication["id"]))
    transition_publication(
        publication_api,
        publication_id,
        "queued",
        "failed",
        {"error_code": "expired_key", "error_message": "expired"},
        "worker",
    )

    failed = client.get(
        f"/api/v1/model-management/publications/{publication_id}"
    ).json()
    retried = client.post(
        f"/api/v1/model-management/publications/{publication_id}/retry",
        headers={"Origin": "http://localhost:5173"},
        json={"api_key": "replacement-test-key"},
    )

    assert failed["error_code"] == "publication_failed"
    assert failed["error_message"] is None
    assert "expired" not in str(failed)
    assert retried.status_code == 200
    assert retried.json()["id"] == str(publication_id)
    assert retried.json()["status"] == "queued"
    assert "replacement-test-key" not in retried.text


def test_active_model_can_queue_release_scoped_credential_rotation(
    publication_api: InMemoryRepository,
) -> None:
    publication = queue_model(publication_api)
    activate(publication_api, str(publication["id"]))

    rotation = client.post(
        f"/api/v1/model-management/gateways/{gateway_id(publication_api)}/credentials/rotate",
        headers={"Origin": "http://localhost:5173"},
        json={
            "model_key": "claude-sonnet-4-6-bedrock",
            "api_key": "rotation-test-key",
        },
    )

    assert rotation.status_code == 202
    assert rotation.json()["publication_kind"] == "credential_rotation"
    assert rotation.json()["status"] == "queued"
    assert "rotation-test-key" not in rotation.text


def test_delete_model_queues_removal_before_physically_deleting_registry_row(
    publication_api: InMemoryRepository,
) -> None:
    model = next(
        item
        for item in publication_api.models
        if item["model_key"] == "gpt-5.6-luna"
    )

    response = client.delete(
        f"/api/v1/model-management/models/{model['id']}",
        headers={"Origin": "http://localhost:5173"},
    )

    assert response.status_code == 202
    publication = response.json()["publication"]
    assert publication["publication_kind"] == "model_remove"
    assert publication["model_key"] == model["model_key"]
    assert "desired_spec" not in publication
    assert any(item["id"] == model["id"] for item in publication_api.models)

    activate(publication_api, publication["id"])

    assert all(item["id"] != model["id"] for item in publication_api.models)


def test_owner_session_can_update_model_prices_without_management_bearer(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    model = next(
        item
        for item in publication_api.models
        if item["model_key"] == "gpt-5.6-luna"
    )
    payload = model_write_payload(model)
    payload.update(
        input_cost_per_million=1.25,
        cached_cost_per_million=0.125,
        cache_write_cost_per_million=1.5625,
        output_cost_per_million=7.5,
    )

    response = client.put(
        f"/api/v1/model-management/models/{model['id']}",
        headers={"Origin": "http://localhost:5173"},
        json=payload,
    )

    assert response.status_code == 200
    updated = next(
        item
        for item in response.json()["models"]
        if item["id"] == str(model["id"])
    )
    assert updated["input_cost_per_million"] == 1.25
    assert updated["cached_cost_per_million"] == 0.125
    assert updated["cache_write_cost_per_million"] == 1.5625
    assert updated["output_cost_per_million"] == 7.5


def test_owner_session_can_change_model_routing_identity_without_management_bearer(
    publication_api: InMemoryRepository,
    management_runtime_service: ModelRuntimeService,
) -> None:
    del management_runtime_service
    model = next(
        item
        for item in publication_api.models
        if item["model_key"] == "gpt-5.6-luna"
    )
    payload = model_write_payload(model)
    payload["model_key"] = "gpt-5.6-luna-rerouted"
    path = f"/api/v1/model-management/models/{model['id']}"
    origin = "http://localhost:5173"

    allowed = client.put(
        path,
        headers={"Origin": origin},
        json=payload,
    )

    assert allowed.status_code == 200
    assert model["model_key"] == "gpt-5.6-luna-rerouted"


def test_non_owner_cannot_read_or_write_publications(
    publication_api: InMemoryRepository,
) -> None:
    model = next(
        item
        for item in publication_api.models
        if item["model_key"] == "gpt-5.6-luna"
    )

    def deny_member() -> None:
        raise HTTPException(status_code=403, detail="Owner role is required")

    member = SessionIdentity(
        id="member-id",
        email="member@contoso.com",
        name="Member",
        role="member",
        method="password",
        session_expires_at=datetime(2026, 8, 17, tzinfo=UTC),
    )
    app.dependency_overrides[require_authenticated_session] = lambda: member
    app.dependency_overrides[require_publication_owner] = deny_member
    queued = client.post(
        "/api/v1/model-management/publications",
        headers={"Origin": "http://localhost:5173"},
        json={},
    )
    listed = client.get("/api/v1/model-management/publications")
    updated = client.put(
        f"/api/v1/model-management/models/{model['id']}",
        headers={
            "Origin": "http://localhost:5173",
            "X-Hive-Role": "owner",
        },
        json=model_write_payload(model),
    )

    assert queued.status_code == 403
    assert listed.status_code == 403
    assert updated.status_code == 403
