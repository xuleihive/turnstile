from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr

from backend.services.client_user_gateway import gateway_verification_key
from backend.services.client_user_store import ClientUserStore
from tests.backend.model_platform.test_apim_onboarding import (
    onboarding_configuration,
    onboarding_plan,
)
from tests.backend.model_platform.test_client_user_service import gateway_identity
from tests.backend.persistence.test_client_user_grants import (
    desktop_postgres as desktop_postgres,
)
from tests.backend.persistence.test_client_user_grants import prepared
from tests.support.paths import REPOSITORY_ROOT
from turnstile_core.config import Settings
from turnstile_core.domain.directory import DirectoryPrincipal
from turnstile_core.domain.gateway_targets import CapabilitySupport
from turnstile_core.domain.models import EnterpriseEntityCatalog
from turnstile_core.integrations.apim_control_plane_contract import (
    PolicyCompilationError,
    PublisherPermissionError,
    RetryablePublicationError,
)
from turnstile_core.integrations.apim_model_availability import compose_availability_parent
from turnstile_core.integrations.apim_onboarding_policy import (
    onboarding_canonical_parent,
    render_onboarding_fixed_program,
)
from turnstile_core.integrations.apim_policy_components import parse_policy, serialize_policy
from turnstile_core.integrations.apim_publisher_client import AzureApimPublisherClient
from turnstile_core.integrations.apim_storage_routes import (
    FixedProgramVerifier,
    FixedRouteProgram,
    _without_fixed_route_parent,
    compile_fixed_route_program,
    upgrade_fixed_pool_program,
)
from turnstile_core.integrations.client_gateway_policy import compose_gateway_user_policy
from turnstile_core.persistence.client_gateway_store import GatewayPublicationUnavailable
from turnstile_core.services.client_gateway_authorization import (
    GatewayUserAuthorizationWorker,
    gateway_user_authorization,
)


def router_source_program(*, legacy: bool = False) -> FixedRouteProgram:
    plan = onboarding_plan()
    program = render_onboarding_fixed_program(
        plan.request, onboarding_configuration(),
        (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
        self_hosted_gateway=CapabilitySupport.UNSUPPORTED,
    )
    baseline = serialize_policy(_without_fixed_route_parent(program.parent_policy, program.binding))
    compiled = compile_fixed_route_program(
        baseline,
        program.binding.model_copy(update={"observer_key_named_value": "unit-router-proof"}),
        canonical_parent=compose_availability_parent(onboarding_canonical_parent(
            (REPOSITORY_ROOT / "infra/policies/foundry-finops-policy.xml").read_text(),
            plan.request.api_id,
        )),
    )
    if legacy:
        public = gateway_verification_key(
            rsa.generate_private_key(public_exponent=65537, key_size=2048), "previous-user-key",
        )
        authenticated = compose_gateway_user_policy(
            compiled.parent_policy, issuer="https://platform.example.com",
            gateway_profile_id=plan.request.gateway_profile_id, public_keys=[public],
            ledger_endpoint=program.binding.ledger_table_endpoint,
            ledger_table=program.binding.ledger_table_name,
        )
        return upgrade_fixed_pool_program(authenticated, compiled.binding)
    return compiled


class JwtGatewayArm:
    def __init__(self, *, failure: str = "none", legacy: bool = False) -> None:
        self.failure = failure
        self.program = router_source_program(legacy=legacy)
        self.endpoint = "https://unit.azure-api.net/llm"
        self.installation = self.program.installation("a" * 64, self.endpoint)
        api_id = self.installation.program.scope.api_id
        self.source_path = "/apis/" + api_id
        self.new_base = self.source_path + "-users"
        settings = Settings(
            azure_subscription_id=str(uuid4()), apim_resource_group="unit",
            apim_service_name="unit", apim_api_id=api_id, apim_gateway_url=self.endpoint,
            apim_probe_subscription_key=SecretStr("test-probe"),
            client_gateway_issuer="https://platform.example.com",
            ledger_table_endpoint=self.program.binding.ledger_table_endpoint,
            ledger_table_name=self.program.binding.ledger_table_name,
        )
        self.client = AzureApimPublisherClient(settings, token_provider=Mock())
        self.key_id = uuid4()
        self.public = gateway_verification_key(
            rsa.generate_private_key(public_exponent=65537, key_size=2048), str(self.key_id),
        )
        self.resources: dict[str, dict[str, Any]] = {
            self.source_path: {
                "path": "llm", "displayName": "Unit", "subscriptionRequired": True,
            },
        }
        self.policies: dict[str, str] = {}
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.before_parent: Callable[[], None] | None = None
        self.before_write: Callable[[str, dict[str, Any]], None] | None = None
        role = (REPOSITORY_ROOT / "infra/modules/control-plane-apim-rbac.bicep").read_text()
        actions = role.split("actions: concat([", 1)[1].split("], oauthActions", 1)[0]
        if failure != "permission":
            actions += role.split(
                "var jwtOnlyActions = userGatewayJwtOnlyEnabled ? [", 1,
            )[1].split("] : []", 1)[0]
        self.allowed_actions = set(re.findall(r"'(Microsoft\.[^']+)'", actions))

    def api_for(self, endpoint: str) -> str:
        return next(
            path for path, properties in self.resources.items()
            if properties.get("path") == urlsplit(endpoint).path.strip("/")
        )

    def request(
        self, method: str, path: str, *, json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None, **kwargs: Any,
    ) -> httpx.Response:
        self.calls.append((method, path, json_body))
        assert "/releases/" not in path, "APIM releases are not a mutable activation CAS"
        resource_types = path.partition("?")[0].strip("/").split("/")[::2]
        action = "Microsoft.ApiManagement/service/" + "/".join(resource_types)
        action += "/write" if method == "PUT" else "/read"
        if action not in self.allowed_actions:
            raise PublisherPermissionError(missing_actions=[action])
        if method == "PUT":
            assert json_body is not None
            if self.before_write is not None:
                self.before_write(path, json_body["properties"])
            if "/policies/" in path:
                assert json_body["properties"]["format"] == "xml"
                value = json_body["properties"]["value"]
                assert len(value.encode()) <= 512 * 1024
                if self.before_parent is not None and "/operations/" not in path:
                    self.before_parent()
                self.policies[path.split("/policies/", 1)[0]] = value
            else:
                self.resources[path] = json_body["properties"]
            return httpx.Response(200, json=json_body)
        if path not in self.resources:
            return httpx.Response(404, json={})
        return httpx.Response(
            200, json={"properties": self.resources[path]},
        )

    def read_policy(self, path: str) -> str | None:
        if path == "/policies/policy?format=rawxml":
            return None
        if path.startswith("/products/"):
            return (
                "<policies><inbound><rate-limit calls='1' renewal-period='60'/>"
                "</inbound></policies>"
            )
        if self.failure == "readback":
            return None
        return self.policies.get(path.split("/policies/", 1)[0])

    def list_resources(self, path: str, **kwargs: Any) -> list[dict[str, Any]]:
        if path == self.source_path + "/products":
            return [{
                "id": self.client._resource_id_base + self.source_path + "/products/unit",
                "name": "unit",
            }] if (
                self.failure == "product"
            ) else []
        prefix = path.removesuffix("/operations") + "/operations/"
        rows = [
            {"name": name.removeprefix(prefix), "properties": properties,
             "id": self.client._resource_id_base + name}
            for name, properties in self.resources.items() if name.startswith(prefix)
        ]
        return rows[:-1] if self.failure == "operations" else rows

    @contextmanager
    def open(self) -> Iterator[AzureApimPublisherClient]:
        try:
            with (
                patch.object(FixedProgramVerifier, "verify") as verifier,
                patch.object(self.client, "_request", side_effect=self.request),
                patch.object(self.client, "_policy_value", side_effect=self.read_policy),
                patch.object(self.client, "_list_all", side_effect=self.list_resources),
                patch.object(
                    self.client, "revision_api_policy", return_value=self.program.parent_policy,
                ),
                patch.object(self.client, "route_program_operations", return_value={
                    name: (*contract, dict(self.program.operation_policies)[name])
                    for name, contract in self.installation.operation_contracts.items()
                }),
            ):
                if self.failure == "source":
                    verifier.side_effect = PolicyCompilationError("Source verification failed")
                yield self.client
        finally:
            self.client.close()


@pytest.mark.parametrize("failure,legacy", [
    ("none", False), ("none", True), ("readback", False), ("operations", False),
    ("product", False), ("source", False), ("permission", False),
])
def test_jwt_only_publisher_verifies_an_immutable_entry_before_authorization(
    failure: str, legacy: bool,
) -> None:
    arm = JwtGatewayArm(failure=failure, legacy=legacy)
    check_writer = Mock()
    guard = Mock(side_effect=lambda _: nullcontext(check_writer))
    with arm.open() as client:
        if failure != "none":
            with pytest.raises((PolicyCompilationError, RetryablePublicationError)) as error:
                client.ensure_user_gateway_jwt_api(
                    installation=arm.installation, signing_key_id=arm.key_id,
                    public_key=arm.public, publication_guard=guard,
                )
            if failure == "permission":
                assert isinstance(error.value, PublisherPermissionError)
                assert error.value.missing_actions == (
                    "Microsoft.ApiManagement/service/apis/operations/write",
                )
            assert not any(
                method == "PUT" and "/releases/" in path for method, path, _ in arm.calls
            )
            assert arm.resources[arm.source_path]["subscriptionRequired"] is True
            return
        url, digest = client.ensure_user_gateway_jwt_api(
            installation=arm.installation, signing_key_id=arm.key_id,
            public_key=arm.public, publication_guard=guard,
        )
        assert re.fullmatch(re.escape(arm.endpoint) + r"-users-[a-f0-9]{24}", url)
        assert len(digest) == 64
        api = arm.api_for(url)
        assert arm.resources[api]["subscriptionRequired"] is False
        assert arm.resources[arm.source_path]["subscriptionRequired"] is True
        assert not any("/subscriptions/" in path for _, path, _ in arm.calls)
        guard.assert_called_once_with(client._resource_id_base + arm.new_base)
        parent = parse_policy(arm.policies[api])
        assert parent.find(
            ".//set-variable[@name='routePersonalRouterEnabled'][@value='@(true)']",
        ) is not None
        for name in ("chat-completions", "microsoft-decision", "models"):
            operation = parse_policy(arm.policies[api + "/operations/" + name])
            inbound = operation.find("inbound")
            assert inbound is not None
            validator = inbound.find(".//validate-jwt")
            assert validator is not None
            keys = validator.findall("issuer-signing-keys/key")
            assert len(keys) == 1 and keys[0].get("id") == str(arm.key_id)
            assert keys[0].get("n") == arm.public["n"]
            assert operation.find(
                ".//set-header[@name='Ocp-Apim-Subscription-Key'][@exists-action='override']",
            ) is None
        writes_in_order = [(path, body) for method, path, body in arm.calls if method == "PUT"]
        assert writes_in_order[0][0] == api
        assert writes_in_order[1][0] == api + "/policies/policy"
        assert all(
            body is not None and 'reason="Preparing"' not in body["properties"].get("value", "")
            for _, body in writes_in_order
        )
        writes = len([call for call in arm.calls if call[0] == "PUT"])
        assert check_writer.call_count == writes + 1
        assert client.ensure_user_gateway_jwt_api(
            installation=arm.installation, signing_key_id=arm.key_id,
            public_key=arm.public, publication_guard=guard,
        ) == (url, digest)
        assert len([call for call in arm.calls if call[0] == "PUT"]) == writes
        assert check_writer.call_count == writes + 2


def test_jwt_ingress_inlines_the_default_service_policy_with_optional_empty_error_phase() -> None:
    arm = JwtGatewayArm()
    global_policy = (
        "<policies><inbound/><backend><forward-request/></backend><outbound/></policies>"
    )
    with (
        arm.open() as client,
        patch.object(client, "_policy_value", side_effect=lambda path: (
            global_policy if path == "/policies/policy?format=rawxml" else arm.read_policy(path)
        )),
    ):
        def publish() -> tuple[str, str]:
            return client.ensure_user_gateway_jwt_api(
                installation=arm.installation, signing_key_id=arm.key_id,
                public_key=arm.public, publication_guard=lambda _: nullcontext(lambda: None),
            )

        result = publish()
        parent = parse_policy(arm.policies[arm.api_for(result[0])])
        assert parent.find("./backend/forward-request") is not None
        assert parent.find("./inbound/validate-jwt") is not None
        assert parent.find(".//set-variable[@name='gatewayUserGrantAllowed']") is not None
        assert parent.find("./on-error") is not None
        assert parent.find("./on-error/base") is None
        writes = len([call for call in arm.calls if call[0] == "PUT"])
        global_policy = global_policy.replace("</policies>", "<on-error/></policies>")
        assert publish() == result
        assert len([call for call in arm.calls if call[0] == "PUT"]) == writes


def test_two_grants_cannot_restage_the_same_jwt_api_after_activation(
    desktop_postgres: ClientUserStore,
) -> None:
    store = desktop_postgres
    arm = JwtGatewayArm()
    grant_ids = []
    selection = {
        "application_id": str(uuid4()), "subscription_id": str(uuid4()),
        "gateway_id": arm.installation.program.scope.target_id,
    }
    for worker in ("grant-one", "grant-two"):
        access, _, _ = prepared(store, selection=selection, credential_version=2)
        grant_id = store.grant(access)["id"]
        grant_ids.append(grant_id)
        store.ensure_gateway_binding(
            grant_id, None, None, credential_version=2, allow_unactivated=True,
        )
        claimed = store.claim_gateway_binding(worker, grant_id=grant_id)
        assert claimed is not None and claimed["lease_owner"] == worker
    previous = arm.new_base + ";rev=previous"
    arm.resources[previous] = {
        "description": "Turnstile JWT-only " + arm.installation.program.scope.target_id,
        "path": "llm-users", "apiRevision": "previous", "subscriptionRequired": False,
    }
    arm.policies[previous] = "<previous-live-policy/>"
    paused, resume = Event(), Event()

    def before_parent() -> None:
        paused.set()
        assert resume.wait(30)

    arm.before_parent = before_parent
    with (
        arm.open() as client,
        ThreadPoolExecutor(max_workers=1) as workers,
    ):
        def publish() -> tuple[str, str]:
            return client.ensure_user_gateway_jwt_api(
                installation=arm.installation, signing_key_id=arm.key_id,
                public_key=arm.public, publication_guard=store.gateway_publication_guard,
            )

        pending = workers.submit(publish)
        try:
            assert paused.wait(30)
            calls = len(arm.calls)
            with pytest.raises(GatewayPublicationUnavailable, match="busy"):
                publish()
            assert len(arm.calls) == calls
            assert arm.policies[previous] == "<previous-live-policy/>"
        finally:
            resume.set()
        result = pending.result(timeout=60)
        writes = len([call for call in arm.calls if call[0] == "PUT"])
        assert publish() == result
        assert len([call for call in arm.calls if call[0] == "PUT"]) == writes
        assert arm.api_for(result[0]) != previous
        assert arm.resources[arm.api_for(result[0])]["subscriptionRequired"] is False
        assert arm.policies[previous] == "<previous-live-policy/>"
        assert all('reason="Preparing"' not in policy for policy in arm.policies.values())
        for grant_id in grant_ids:
            store.revoke(grant_id)


def test_jwt_api_writer_failure_releases_the_target_for_a_safe_retry(
    desktop_postgres: ClientUserStore,
) -> None:
    arm = JwtGatewayArm(failure="readback")
    with arm.open() as client:
        def publish() -> tuple[str, str]:
            return client.ensure_user_gateway_jwt_api(
                installation=arm.installation, signing_key_id=arm.key_id,
                public_key=arm.public, publication_guard=desktop_postgres.gateway_publication_guard,
            )

        with pytest.raises(RetryablePublicationError, match="readback"):
            publish()
        assert not any(
            method == "PUT" and "/releases/" in path for method, path, _ in arm.calls
        )
        arm.failure = "none"
        result = publish()
        assert arm.resources[arm.api_for(result[0])]["subscriptionRequired"] is False


@pytest.mark.parametrize("boundary", ["api-create", "parent", "operation", "operation-policy"])
@pytest.mark.parametrize("different_program", [False, True])
def test_late_write_after_lock_loss_cannot_poison_the_successor(
    desktop_postgres: ClientUserStore,
    boundary: str,
    different_program: bool,
) -> None:
    store = desktop_postgres
    arm = JwtGatewayArm()
    connections: list[psycopg.Connection[Any]] = []
    connection = store._connection

    @contextmanager
    def remember_connection() -> Iterator[psycopg.Connection[Any]]:
        with connection() as current:
            connections.append(current)
            yield current

    with (
        arm.open() as client,
        patch.object(store, "_connection", side_effect=remember_connection),
    ):
        def publish() -> tuple[str, str]:
            return client.ensure_user_gateway_jwt_api(
                installation=arm.installation, signing_key_id=arm.key_id,
                public_key=arm.public, publication_guard=store.gateway_publication_guard,
            )

        successor: list[tuple[str, str]] = []
        completed: dict[str, str] = {}

        def finish_after_successor(path: str, properties: dict[str, Any]) -> None:
            matches = {
                "api-create": properties.get("subscriptionRequired") is False,
                "parent": "value" in properties and "/operations/" not in path,
                "operation": "method" in properties,
                "operation-policy": "value" in properties and "/operations/" in path,
            }
            if not matches[boundary]:
                return
            arm.before_write = None
            connections[0].close()
            if different_program:
                arm.key_id = uuid4()
                arm.public = gateway_verification_key(
                    rsa.generate_private_key(public_exponent=65537, key_size=2048),
                    str(arm.key_id),
                )
            successor.append(publish())
            api = arm.api_for(successor[0][0])
            completed.update({
                key: value for key, value in arm.policies.items()
                if key == api or key.startswith(api + "/")
            })

        arm.before_write = finish_after_successor
        with pytest.raises((GatewayPublicationUnavailable, RetryablePublicationError)):
            publish()
        assert len(successor) == 1
        api = arm.api_for(successor[0][0])
        assert arm.resources[api]["subscriptionRequired"] is False
        assert all(arm.policies[path] == policy for path, policy in completed.items())
        assert 'reason="Preparing"' not in arm.policies[api]
        assert all(
            'reason="Preparing"' not in policy
            for path, policy in arm.policies.items() if path.startswith(api + "/")
        )
        assert not any("/releases/" in path for _, path, _ in arm.calls)
        api_ids = {path for path, row in arm.resources.items()
                   if row.get("description", "").startswith("Turnstile JWT-only ")}
        assert len(api_ids) == (2 if different_program else 1)
        writes = len([call for call in arm.calls if call[0] == "PUT"])
        assert publish() == successor[0]
        assert len([call for call in arm.calls if call[0] == "PUT"]) == writes


@pytest.mark.parametrize("damaged", ["parent", "operation", "unexpected", "legacy"])
def test_jwt_api_recovers_only_known_preparing_and_preserves_legacy_revisions(damaged: str) -> None:
    arm = JwtGatewayArm()
    staging = (
        '<policies><inbound><return-response><set-status code="503" reason="Preparing"/>'
        "</return-response></inbound><backend><base/></backend><outbound><base/></outbound>"
        "<on-error><base/></on-error></policies>"
    )
    legacy = arm.new_base + ";rev=jwt-previous"
    if damaged == "legacy":
        arm.resources[legacy] = {
            "description": "Turnstile JWT-only " + arm.installation.program.scope.target_id,
            "path": "llm-users", "apiRevision": "jwt-previous", "subscriptionRequired": False,
        }
        arm.policies[legacy] = staging
    with arm.open() as client:
        def publish() -> tuple[str, str]:
            return client.ensure_user_gateway_jwt_api(
                installation=arm.installation, signing_key_id=arm.key_id,
                public_key=arm.public, publication_guard=lambda _: nullcontext(lambda: None),
            )

        result = publish()
        api = arm.api_for(result[0])
        damaged_path = api + (
            "/operations/chat-completions" if damaged == "operation" else ""
        )
        expected = arm.policies[damaged_path]
        if damaged != "legacy":
            arm.policies[damaged_path] = "<unexpected/>" if damaged == "unexpected" else staging
        calls = len(arm.calls)
        if damaged == "unexpected":
            with pytest.raises(PolicyCompilationError, match="approved program"):
                publish()
            assert not any(method == "PUT" for method, _, _ in arm.calls[calls:])
            return
        assert publish() == result
        assert arm.policies[damaged_path] == expected
        if damaged == "legacy":
            assert arm.policies[legacy] == staging
            assert not any(
                method == "PUT" and (path == legacy or path.startswith(legacy + "/"))
                for method, path, _ in arm.calls
            )
        else:
            assert [path for method, path, _ in arm.calls[calls:] if method == "PUT"] == [
                damaged_path + "/policies/policy",
            ]
        assert 'reason="Preparing"' not in arm.policies[api]
        calls = len(arm.calls)
        assert publish() == result
        assert not any(method == "PUT" for method, _, _ in arm.calls[calls:])


@pytest.mark.parametrize("defect", ["owner", "contract", "parent"])
def test_jwt_api_rejects_unexpected_owned_artifact_drift_before_writes(defect: str) -> None:
    arm = JwtGatewayArm()
    with arm.open() as client:
        def publish() -> tuple[str, str]:
            return client.ensure_user_gateway_jwt_api(
                installation=arm.installation, signing_key_id=arm.key_id,
                public_key=arm.public, publication_guard=lambda _: nullcontext(lambda: None),
            )
        endpoint, _ = publish()
        api = arm.api_for(endpoint)
        if defect == "owner":
            arm.resources[api]["description"] = "foreign"
        elif defect == "contract":
            arm.resources[api + "/operations/chat-completions"]["method"] = "DELETE"
        else:
            arm.policies.pop(api)
        calls = len(arm.calls)
        with pytest.raises(PolicyCompilationError):
            publish()
        assert not any(method == "PUT" for method, _, _ in arm.calls[calls:])


@pytest.mark.parametrize("delay", [0, 45, 120])
def test_delayed_jwt_projection_never_extends_freshness_from_publication_time(delay: int) -> None:
    identity = gateway_identity()
    now = datetime.now(UTC)
    observed = now - timedelta(seconds=delay)
    selection = {
        "application_id": str(identity.application_id), "subscription_id": str(uuid4()),
        "gateway_id": str(identity.gateway_profile_id),
    }
    grant = {
        **identity.model_dump(), "selection": selection,
        "source_subscription_id": UUID(selection["subscription_id"]),
        "credential_version": 2, "active_grant": identity.grant_id,
        "authorization_observed_at": observed, "activated": True, "revoked": False,
        "enabled": True, "status": "active", "expires_at": now + timedelta(days=30),
        "refresh_expires_at": now + timedelta(days=7), "image_revision": 1,
        "image_expires_at": None,
    }
    principal = DirectoryPrincipal(
        account_id=identity.user_id, email="person@example.test", role="member",
        permission_revision=identity.permission_revision,
    )
    linked = {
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
    state = gateway_user_authorization(grant, principal, linked, catalog, now=now)
    assert state.expires_at == observed + timedelta(seconds=60)
    assert state.expires_at <= observed + timedelta(seconds=90)
    assert (state.expires_at <= now) is (delay >= 60)


@pytest.mark.parametrize("busy", [False, True])
def test_jwt_preparation_publishes_no_user_authorization_before_grant_activation(
    busy: bool,
) -> None:
    from turnstile_core.domain.client_gateway import GatewayUserGrantState
    from turnstile_core.security import CredentialCipher

    identity = gateway_identity()
    signing_id = uuid4()
    store, projection, publisher = Mock(), Mock(), Mock()
    store.claim_gateway_binding.return_value = {
        "grant_id": identity.grant_id, "claimed_grant_revision": identity.grant_revision,
        "claimed_user_revision": identity.user_revision,
    }
    grant = {
        "grant_id": identity.grant_id, "activated": False, "credential_version": 2,
        "gateway_profile_id": identity.gateway_profile_id,
    }
    store.gateway_authorization.return_value = grant
    store.active_gateway_signing_key.return_value = {
        "id": signing_id, "public_key": {"kid": str(signing_id)},
    }
    store.complete_gateway_binding.return_value = True
    installation = Mock()
    installation.router_enabled = True
    installation.program.program_sha256 = "a" * 64
    state = GatewayUserGrantState(
        identity=identity, active=False, expires_at=datetime.now(UTC) + timedelta(seconds=60),
    )
    publisher.ensure_user_gateway_jwt_api.return_value = (
        "https://gateway.example/api-users-" + "c" * 24, "b" * 64,
    )
    if busy:
        publisher.ensure_user_gateway_jwt_api.side_effect = GatewayPublicationUnavailable("busy")
    worker = GatewayUserAuthorizationWorker(
        store, Mock(), Settings(client_gateway_jwt_only_enabled=False).model_copy(update={
            "client_gateway_jwt_only_enabled": True,
        }), projection, Mock(spec=CredentialCipher), lambda _: publisher,
    )
    with (
        patch.object(worker, "_authorization",
                     return_value=(state, "original-source")) as authorization,
        patch("turnstile_core.services.client_gateway_authorization.gateway_user_installation",
              return_value=installation),
        patch.object(worker, "_revoke") as revoke,
    ):
        assert worker.run_once("worker") == {
            "grant_id": identity.grant_id, "status": "pending" if busy else "ready",
        }
        publisher.ensure_user_gateway_jwt_api.assert_called_once_with(
            installation=installation, signing_key_id=signing_id,
            public_key={"kid": str(signing_id)}, publication_guard=store.gateway_publication_guard,
        )
        revoke.assert_not_called()
        if busy:
            store.defer_gateway_binding.assert_called_once_with(identity.grant_id, "worker")
            store.record_jwt_gateway.assert_not_called()
            store.complete_gateway_binding.assert_not_called()
            projection.publish.assert_not_called()
            return
        assert all(call.kwargs.get("staging") is True for call in authorization.call_args_list)
        worker.refresh_authorizations(grant_id=identity.grant_id)
    projection.publish.assert_not_called()
    projection.publish_application_binding.assert_not_called()
    store.record_jwt_gateway.assert_called_once_with(
        identity.grant_id, "worker", "https://gateway.example/api-users-" + "c" * 24, "b" * 64,
        "a" * 64, signing_id,
        router_enabled=True,
    )
