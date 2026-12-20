from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime
from functools import lru_cache, partial
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import cast
from uuid import UUID, uuid5

import azure.functions as func
import httpx
import psycopg

from turnstile_core.config import Settings, get_settings
from turnstile_core.domain.control_plane import GatewayReleaseRetentionPolicy
from turnstile_core.domain.gateway_targets import ApimTargetArmInventory
from turnstile_core.domain.model_availability import (
    ModelAvailabilityCommand,
    ModelAvailabilityConflict,
    ModelAvailabilityOperation,
    ModelAvailabilityState,
    ModelAvailabilityUnavailable,
)
from turnstile_core.domain.storage_routes import (
    FixedProgramInstallation,
    PublisherProgramCutover,
    canonical_document,
    document_digest,
)
from turnstile_core.integrations.apim_control_plane import (
    ApimPolicyCompiler,
    ApimPublisherClient,
    PolicyCompilationError,
    RetryablePublicationError,
)
from turnstile_core.integrations.apim_onboarding_policy import onboarding_canonical_parent
from turnstile_core.integrations.apim_publisher_client import AzureApimPublisherClient
from turnstile_core.integrations.apim_storage_routes import FixedProgramVerifier
from turnstile_core.integrations.apim_target_client_factory import (
    ApimTargetClientConfigResolver,
    AzureApimGatewayManagementClientResolver,
    AzureApimPublisherClientResolver,
    apim_target_client_config_resolver,
    resolve_apim_target_settings,
)
from turnstile_core.integrations.atomic_ledger import AtomicTableLedger
from turnstile_core.integrations.ledger import TableStorageLedger
from turnstile_core.integrations.publisher_queue import PUBLISHER_QUEUE, PublisherWork
from turnstile_core.persistence.client_gateway_store import ClientGatewayStore
from turnstile_core.persistence.factory import create_repository
from turnstile_core.persistence.repository import QueryRepository
from turnstile_core.security import CredentialCipher
from turnstile_core.services.apim_onboarding import (
    build_apim_onboarding_service,
    initialized_apim_targets,
)
from turnstile_core.services.apim_onboarding_ledger import enroll_self_hosted_gateway_protocol
from turnstile_core.services.application_provisioning_ledger import (
    prepare_application_ledger,
    project_application_rate_limit,
)
from turnstile_core.services.budget_settlement import (
    BudgetScopeRepository,
    BudgetScopeService,
    initialize_model_prices,
)
from turnstile_core.services.client_gateway_authorization import (
    GatewayUserAuthorizationWorker,
    UserGatewayPublisher,
    configured_gateway_user_parent,
    gateway_user_program_ready,
)
from turnstile_core.services.client_gateway_projection import GatewayUserGrantProjection
from turnstile_core.services.gateway_publication_worker import GatewayPublicationWorker
from turnstile_core.services.gateway_release_operation_worker import (
    GatewayReleaseOperationWorker,
)
from turnstile_core.services.model_availability import (
    ModelAvailabilityCoordinator,
    ModelAvailabilityRepository,
    ModelAvailabilityService,
    ModelAvailabilityWorker,
    project_model_availability,
)
from turnstile_core.services.route_publication import RouteConfigurationExecutor
from turnstile_core.services.storage_route_publisher import (
    FixedRoutePublisherFactory,
    register_verified_program_upgrade,
)

app = func.FunctionApp()
logger = logging.getLogger(__name__)
_model_availability_context_lock = Lock()


@app.queue_trigger(arg_name="message", queue_name=PUBLISHER_QUEUE, connection="AzureWebJobsStorage")
def process_publisher_work(message: func.QueueMessage) -> None:
    work = PublisherWork.model_validate_json(message.get_body())
    settings = get_settings()
    if work.kind in {"directory_sync", "directory_projection", "user_gateway"}:
        _process_directory_work(work, settings)
        return
    if (not settings.control_plane_enabled
            or (work.kind in {"publication", "bootstrap"}
                and not settings.gateway_publication_worker_enabled)
            or (work.kind == "release" and not settings.gateway_release_worker_enabled)):
        raise RuntimeError("Publisher worker is not enabled")
    match work.kind:
        case "publication":
            processed = publish_gateway_changes(work.work_id)
        case "availability":
            processed = synchronize_model_availability(work.work_id)
        case "availability_target":
            _run_model_availability(recovery_target=work.work_id)
            return
        case "release":
            processed = process_gateway_release_operations(work.work_id)
        case "native_gateway" | "bootstrap":
            _process_gateway_setup(work, settings)
            return
    if not processed:
        if not settings.database_url:
            raise RuntimeError("Publisher work cannot be deferred without its database")
        with psycopg.connect(settings.database_url, connect_timeout=10) as connection:
            connection.execute(
                "SELECT defer_unclaimed_publisher_work(%s, %s)", (work.kind, work.work_id),
            )


def _process_directory_work(work: PublisherWork, settings: Settings) -> None:
    enabled = {
        "directory_sync": settings.directory_sync_enabled,
        "directory_projection": settings.directory_identity_projection_enabled,
        "user_gateway": settings.control_plane_enabled,
    }
    if not enabled[work.kind]:
        return
    if not settings.database_url:
        raise RuntimeError("Directory Publisher work requires its database")
    delay = 20 if work.kind == "user_gateway" else 0
    try:
        if work.kind == "directory_sync":
            synchronize_directory(work.work_id)
        elif work.kind == "directory_projection":
            project_directory_identities(work.work_id)
        else:
            process_user_gateway_authorizations(work.work_id)
    except Exception:
        delay = 30
        raise
    finally:
        with psycopg.connect(settings.database_url, connect_timeout=10) as connection:
            connection.execute(
                "SELECT schedule_directory_publisher_work(%s,%s,%s)",
                (work.kind, work.work_id, delay),
            )


def _process_gateway_setup(work: PublisherWork, settings: Settings) -> None:
    try:
        if work.kind == "native_gateway":
            if not initialize_native_gateway_program(work.work_id):
                return
        else:
            publish_gateway_changes(bootstrap_target=work.work_id)
            return
    except (RetryablePublicationError, ModelAvailabilityUnavailable, httpx.TransportError) as error:
        logger.warning("Publisher setup deferred kind=%s error=%s", work.kind, type(error).__name__)
    except PolicyCompilationError as error:
        if work.kind != "native_gateway":
            raise
        # A registered container can be reachable before it has loaded its policy.
        logger.warning("Native Gateway setup deferred: %s", type(error).__name__)
    if not settings.database_url:
        raise RuntimeError("Publisher setup cannot be scheduled without its database")
    with psycopg.connect(settings.database_url, connect_timeout=10) as connection:
        connection.execute(
            """WITH scheduled AS (
                   INSERT INTO publisher_work_delivery (kind, work_id, available_at)
                   VALUES (%s, %s, now() + interval '30 seconds')
                   ON CONFLICT (kind, work_id) DO NOTHING
                   RETURNING work_id
               ) SELECT pg_notify('turnstile_publisher_work', '') FROM scheduled""",
            (work.kind, work.work_id),
        )


def _close_repository(repository: object) -> None:
    close = getattr(repository, "close", None)
    if close is not None:
        close()


def _worker_id() -> str:
    # Flex Consumption sets no WEBSITE_INSTANCE_ID; the fallback appears in publication audit.
    return os.environ.get("WEBSITE_INSTANCE_ID", "control-plane")[:128]


@app.route(
    route="model-programs/{target_id}/cutover", methods=["POST"],
    trigger_arg_name="request",
    auth_level=func.AuthLevel.FUNCTION,
)
def cutover_gateway_program(request: func.HttpRequest) -> func.HttpResponse:
    settings = get_settings()
    if not settings.control_plane_enabled:
        return func.HttpResponse(status_code=503)
    expected = request.headers.get("If-Match", "")
    try:
        target = UUID(request.route_params.get("target_id", ""))
        write = PublisherProgramCutover.model_validate_json(request.get_body())
        if len(expected) != 64 or any(
            character not in "0123456789abcdef" for character in expected
        ):
            return func.HttpResponse(status_code=400)
    except ValueError:
        return func.HttpResponse(status_code=400)
    if str(target) != write.upgrade.installation.program.scope.target_id:
        return func.HttpResponse(status_code=409)
    repository = create_repository(settings)
    try:
        register_verified_program_upgrade(
            repository, apim_target_client_config_resolver(repository, settings),
            write.upgrade, expected, parent_policy=write.parent_policy,
            expected_parent_etag=write.expected_parent_etag,
            operation_policies=write.operation_policies or None,
            expected_operation_etags=write.expected_operation_etags or None,
            original_parent_policy=write.original_parent_policy,
            responses_display_encoding_source=write.responses_display_encoding_source,
        )
        return func.HttpResponse(
            write.upgrade.model_dump_json(), mimetype="application/json",
            headers={"Cache-Control": "no-store"}, status_code=200,
        )
    except ValueError:
        return func.HttpResponse(
            '{"code":"program_cutover_unconfirmed","readback_required":true}',
            mimetype="application/json", status_code=409,
        )
    finally:
        _close_repository(repository)


def _project_model_availability(
    repository: QueryRepository, settings: Settings, model_id: UUID,
) -> ModelAvailabilityState:
    if not settings.ledger_table_endpoint:
        raise ValueError("Model availability projection requires the configured store")
    with TableStorageLedger(
        settings.ledger_table_endpoint, settings.ledger_table_name, timeout=2,
    ) as store:
        return project_model_availability(
            cast(ModelAvailabilityRepository, repository), store, model_id,
        )


def synchronize_model_availability(model_id: UUID | None) -> bool:
    return bool(_run_model_availability(model_id=model_id))


@app.route(route="model-availability/{model_id}/prepare", methods=["POST"],
           trigger_arg_name="request", auth_level=func.AuthLevel.FUNCTION)
def prepare_model_availability(request: func.HttpRequest) -> func.HttpResponse:
    try:
        model_id = UUID(request.route_params.get("model_id", ""))
        submit = request.params.get("submit") == "true"
        command, actor = None, ""
        if submit:
            body = json.loads(request.get_body())
            command = ModelAvailabilityCommand.model_validate(body["command"])
            actor = body["actor"]
            if not isinstance(actor, str) or not 1 <= len(actor) <= 255:
                raise ValueError("Availability actor is invalid")
    except (ValueError, KeyError, TypeError):
        return func.HttpResponse(status_code=400)
    process = request.params.get("process") == "true"
    try:
        if submit:
            operation = cast(ModelAvailabilityOperation, _run_model_availability(
                model_id=model_id, command=command, actor=actor,
            ))
            return func.HttpResponse(operation.model_dump_json(), mimetype="application/json",
                                     status_code=202)
        ready = _run_model_availability(model_id=model_id, prepare=not process) or process
    except LookupError:
        return func.HttpResponse(status_code=404)
    except ModelAvailabilityConflict:
        return func.HttpResponse(status_code=409)
    except (ModelAvailabilityUnavailable, PolicyCompilationError, httpx.HTTPError):
        ready = False
    return func.HttpResponse(status_code=204 if ready else 503)


def initialize_native_gateway_program(deployment_id: UUID) -> bool:
    settings = get_settings()
    if not settings.control_plane_enabled:
        return False
    repository = create_repository(settings)
    try:
        configurations = apim_target_client_config_resolver(repository, settings)
        factory = FixedRoutePublisherFactory(
            repository, configurations,
            active_fence=lambda target: _publication_budget_configuration(
                target, repository, settings,
            ),
            availability_projector=lambda model_id: _project_model_availability(
                repository, settings, model_id,
            ),
            cipher=CredentialCipher.from_settings(settings),
        )

        def verify_availability(target_id: UUID, digest: str) -> None:
            if not settings.ledger_table_endpoint:
                raise ModelAvailabilityUnavailable("Publisher model availability is not configured")
            clients = AzureApimPublisherClientResolver(configurations)
            try:
                ModelAvailabilityCoordinator(
                    repository, clients, settings.ledger_table_endpoint, settings.ledger_table_name,
                    fixed_program_verifier=factory.verify_availability,
                ).verify_target(target_id, digest)
            finally:
                clients.close()

        return factory.initialize_native_gateway_program(
            deployment_id, verify_availability=verify_availability,
        )
    finally:
        _close_repository(repository)


@lru_cache(maxsize=1)
def _model_availability_context() -> tuple[QueryRepository, ApimTargetClientConfigResolver]:
    settings = get_settings()
    repository = create_repository(settings, autocommit=True)
    return repository, apim_target_client_config_resolver(repository, settings)


def _run_model_availability(
    *, model_id: UUID | None = None, prepare: bool = False,
    command: ModelAvailabilityCommand | None = None, actor: str = "",
    recovery_target: UUID | None = None,
) -> bool | ModelAvailabilityOperation:
    settings = get_settings()
    if not settings.control_plane_enabled or not settings.ledger_table_endpoint:
        if model_id is not None:
            raise ModelAvailabilityUnavailable("Publisher model availability is not configured")
        return False
    with _model_availability_context_lock:
        repository, configurations = _model_availability_context()
    clients: AzureApimPublisherClientResolver | None = None
    try:
        if not repository.model_availability_supported():
            if model_id is not None:
                raise ModelAvailabilityUnavailable("Model availability migration is not installed")
            return False
        availability = cast(ModelAvailabilityRepository, repository)
        endpoint = settings.ledger_table_endpoint
        recovery = (
            availability.claim_model_availability_target_recovery(recovery_target)
            if recovery_target is not None else None
        )
        if recovery_target is not None and recovery is None:
            return False

        repaired = False

        def repair_projections() -> None:
            nonlocal repaired
            if repaired:
                return
            assert recovery is not None
            with TableStorageLedger(endpoint, settings.ledger_table_name, timeout=2) as store:
                for subject, revision in recovery[1].items():
                    project_model_availability(
                        availability, store, subject, expected_revision=revision,
                    )
            repaired = True

        clients = AzureApimPublisherClientResolver(configurations)
        fixed_routes = FixedRoutePublisherFactory(
            repository, configurations,
            active_fence=lambda target: _publication_budget_configuration(
                target, repository, settings,
            ),
            availability_projector=lambda model_id: _project_model_availability(
                repository, settings, model_id,
            ),
        )
        coordinator = ModelAvailabilityCoordinator(
            repository, clients, endpoint, settings.ledger_table_name,
            fixed_program_verifier=partial(
                fixed_routes.verify_availability, repair_projections=repair_projections,
            ) if recovery is not None else fixed_routes.verify_availability,
        )
        if recovery_target is not None and recovery is not None:
            try:
                coverage = coordinator.verify_target(
                    recovery_target, recovery[0], repair_projections=repair_projections,
                )
            except (
                ModelAvailabilityUnavailable, ModelAvailabilityConflict, PolicyCompilationError,
                RetryablePublicationError, httpx.HTTPError,
            ) as error:
                logger.warning("Availability recovery deferred target=%s error=%s",
                               recovery_target, type(error).__name__)
            else:
                availability.finish_model_availability_target_recovery(coverage)
            return True
        if command is not None:
            assert model_id is not None
            return ModelAvailabilityService(
                cast(ModelAvailabilityRepository, repository), prepare=coordinator.prepare_model,
            ).change(model_id, command, actor)
        if prepare:
            assert model_id is not None
            coordinator.prepare_model(model_id)
            return True
        worker = ModelAvailabilityWorker(
            cast(ModelAvailabilityRepository, repository),
            lambda: TableStorageLedger(endpoint, settings.ledger_table_name, timeout=2),
            coordinator.verify,
        )
        return worker.run_once(_worker_id(), model_id=model_id) if model_id is not None \
            else worker.run_once(_worker_id())
    finally:
        if clients is not None:
            clients.close()


def _parent_policy_overrides(
    policy_path: Path, repository: QueryRepository | None = None,
) -> dict[UUID, str]:
    settings = get_settings()
    overrides = {}
    if getattr(settings, "apim_legacy_target_compatibility_enabled", False):
        if repository is not None:
            settings = resolve_apim_target_settings(repository, settings)
        if settings.apim_gateway_profile_id is None:
            raise ValueError("Legacy APIM configuration requires APIM_GATEWAY_PROFILE_ID")
        overrides[settings.apim_gateway_profile_id] = policy_path.with_name(
            "foundry-finops-policy.schema1.xml"
        ).read_text(encoding="utf-8")
    targets = getattr(settings, "budget_execution_target_ids", [])
    if targets:
        from turnstile_core.integrations.apim_budget_execution import (
            compose_budget_execution_parent,
        )
        source = policy_path.read_text(encoding="utf-8")
        for target in targets:
            if target in overrides:
                raise RuntimeError("Execution cannot silently replace a schema-one target")
            overrides[target] = compose_budget_execution_parent(
                source, source, enabled=True,
                delegation=settings.budget_delegation_trust.get(target),
            )
    if repository is not None and getattr(settings, "apim_target_registry_enabled", False):
        source = policy_path.read_text(encoding="utf-8")
        for target, request in initialized_apim_targets(repository).items():
            if target in overrides:
                raise ValueError("Initialized APIM cannot use a manual parent override")
            overrides[target] = onboarding_canonical_parent(source, request.api_id)
    if getattr(settings, "client_gateway_enabled", False):
        for target, parent in list(overrides.items()):
            if repository is not None and gateway_user_program_ready(repository, target):
                overrides[target] = configured_gateway_user_parent(parent, target, settings)
    return overrides


def _budget_configuration(
    gateway_id: UUID, repository: QueryRepository, settings: Settings,
    *, ledger: AtomicTableLedger | None = None,
) -> dict[str, object]:
    automatic = gateway_id not in settings.budget_execution_target_ids
    initialized = (
        initialized_apim_targets(repository)
        if getattr(settings, "apim_target_registry_enabled", False) else {}
    )
    if (
        not settings.budget_execution_enabled
        or (automatic and not settings.apim_target_registry_enabled)
        or not settings.ledger_table_endpoint
    ):
        raise ValueError("Budget publication target is not enabled")
    if automatic:
        gateways = repository.get_gateway_profiles([gateway_id])
        if (
            len(gateways) != 1 or gateways[0]["id"] != gateway_id
            or gateways[0].get("implementation") != "apim" or not gateways[0].get("enabled")
        ):
            raise ValueError("Budget publication target is not enabled")
        if gateway_id not in initialized:
            installation = repository.effective_gateway_publication(gateway_id)
            if (
                installation is None or installation["status"] != "active"
                or str(installation["gateway_profile_id"]) != str(gateway_id)
                or not isinstance(
                    installation.get("resource_manifest", {}).get("fixed_route_program"), dict,
                )
            ):
                raise ValueError("Budget publication target has no current fixed installation")
    target = repository.get_apim_target(gateway_id)
    if target is None:
        raise ValueError("Budget publication target is unavailable")
    service = str(target["service_name"]).lower()
    partition = f"budget-protocol|{hashlib.sha256(service.encode()).hexdigest()}|{target['api_id']}"
    ledger_context = (nullcontext(ledger) if ledger is not None else AtomicTableLedger(
        settings.ledger_table_endpoint, settings.ledger_table_name, timeout=2,
    ))
    with ledger_context as store:
        entity = store.read_entity(partition, "F")
    fence = json.loads(entity["Document"]) if entity is not None else None
    if (
        not isinstance(fence, dict) or fence.get("protocol_version") != 2
        or fence.get("mode") != "active" or fence.get("gateway_profile_id") != str(gateway_id)
        or fence.get("api_id") != target["api_id"]
        or str(fence.get("apim_service_id", "")).lower() != service
    ):
        raise ValueError("Budget publication fence does not match its registered target")
    if automatic or gateway_id in initialized:
        if not isinstance(repository, BudgetScopeRepository):
            raise ValueError("Initialized APIM requires durable budget execution enrollment")
        rollout = repository.active_budget_execution_rollout()
        if (
            rollout is None or gateway_id not in rollout["gateway_profile_ids"]
            or str(rollout["epoch"]) != fence.get("epoch")
        ):
            raise ValueError("Initialized APIM is not enrolled in the current budget execution")
    return fence


def _publication_budget_configuration(
    gateway_id: UUID, repository: QueryRepository, settings: Settings,
    *, ledger: AtomicTableLedger | None = None,
) -> dict[str, object]:
    fence = (_budget_configuration(gateway_id, repository, settings) if ledger is None
             else _budget_configuration(gateway_id, repository, settings, ledger=ledger))
    policies = settings.budget_request_policies.get(gateway_id)
    model_policies = settings.budget_model_request_policies.get(gateway_id)
    approved = settings.budget_approved_model_contracts.get(gateway_id)
    if not policies and not approved and not model_policies:
        return fence
    return {
        **fence,
        **({"request_policies": {
            operation: policy.model_dump(mode="json") for operation, policy in policies.items()
        }} if policies else {}),
        **({"model_request_policies": {
            str(model_id): policy.model_dump(mode="json")
            for model_id, policy in model_policies.items()
        }} if model_policies else {}),
        **({"approved_model_contracts": {
            str(model_id): contract.model_dump(mode="json")
            for model_id, contract in approved.items()
        }} if approved else {}),
    }


def _enroll_gateway_protocol(
    inventory: ApimTargetArmInventory,
    client: ApimPublisherClient,
    repository: QueryRepository,
    settings: Settings,
    canonical_parent: str | None,
    before_write: Callable[[], None] | None = None,
) -> tuple[str, ...]:
    if not settings.budget_execution_enabled:
        return ()
    initialized = (
        initialized_apim_targets(repository) if settings.apim_target_registry_enabled else {}
    )
    if (
        inventory.gateway_profile_id not in settings.budget_execution_target_ids
        and inventory.gateway_profile_id not in initialized
    ):
        return ()
    if not settings.ledger_table_endpoint or canonical_parent is None:
        raise PolicyCompilationError(
            "Gateway registration requires its ledger and canonical policy"
        )
    fence = _budget_configuration(inventory.gateway_profile_id, repository, settings)

    def verify_fixed() -> None:
        current = repository.effective_gateway_publication(inventory.gateway_profile_id)
        if current is None:
            raise PolicyCompilationError("Gateway registration fixed baseline is unavailable")
        gateways = repository.get_gateway_profiles([inventory.gateway_profile_id])
        if len(gateways) != 1 or gateways[0]["id"] != inventory.gateway_profile_id:
            raise PolicyCompilationError("Gateway registration target is unavailable")
        raw = current.get("resource_manifest", {}).get("fixed_route_program")
        if not isinstance(raw, dict):
            raise PolicyCompilationError("Gateway registration fixed program is unavailable")
        installed = FixedProgramInstallation.model_validate_json(canonical_document(raw))
        from turnstile_core.persistence.repository_support import (
            _registered_program_installation,
        )

        installed = _registered_program_installation(
            str(current["id"]), installed, gateways[0].get("config") or {},
        )
        configurations = apim_target_client_config_resolver(repository, settings)
        config = configurations.resolve(
            inventory.gateway_profile_id, include_probe_credentials=True,
        )
        if (
            installed.native_gateway_scope is not True
            or installed.program.scope.target_id != str(inventory.gateway_profile_id)
            or installed.program.scope.api_id != inventory.api_id
            or installed.program.api_revision != inventory.api_revision
            or installed.target_identity_sha256 != config.route_target_identity_sha256
            or installed.gateway_endpoint != str(config.settings.apim_gateway_url).rstrip("/")
            or config.settings.apim_probe_subscription_key is None
        ):
            raise PolicyCompilationError("Gateway registration fixed program binding changed")
        with httpx.Client(timeout=30.0, follow_redirects=False) as http:
            management = AzureApimPublisherClient(config.settings, client=http)
            verifier = FixedProgramVerifier(
                installed, management, config.settings.apim_probe_subscription_key, http,
            )
            verifier.verify()

    with AtomicTableLedger(
        settings.ledger_table_endpoint, settings.ledger_table_name, timeout=2,
    ) as ledger:
        return enroll_self_hosted_gateway_protocol(
            repository, ledger, inventory, fence, client, canonical_parent,
            before_write=before_write,
            verify_fixed_program=verify_fixed,
        )


def project_directory_identities(instance_id: UUID) -> None:
    settings = get_settings()
    if not settings.directory_identity_projection_enabled:
        return
    from turnstile_core.integrations.directory_identity_table import TableDirectoryIdentityStore
    from turnstile_core.persistence.directory_store import directory_store
    from turnstile_core.services.directory_projection import DirectoryProjectionWorker

    if not settings.database_url or not settings.ledger_table_endpoint:
        logger.error("Directory identity projection requires PostgreSQL and the existing ledger")
        return
    store = directory_store(settings.database_url)
    if store.state()["instance_id"] != instance_id:
        raise ValueError("Directory projection event belongs to another instance")
    with TableDirectoryIdentityStore(
        settings.ledger_table_endpoint, settings.ledger_table_name
    ) as writer:
        result = DirectoryProjectionWorker(store, writer).run_once(
            worker_id=os.environ.get("WEBSITE_INSTANCE_ID", "directory-projector-local")[:128],
        )
    if result:
        logger.info("Directory projection %s advanced to %s", result["id"], result["status"])


def synchronize_directory(connection_id: UUID) -> None:
    settings = get_settings()
    if not settings.directory_sync_enabled:
        return
    from turnstile_core.integrations.entra_directory import GraphDirectoryClient
    from turnstile_core.persistence.directory_store import directory_store
    from turnstile_core.services.directory_sync_worker import DirectorySyncWorker

    if not settings.database_url:
        logger.error("Directory synchronization requires PostgreSQL")
        return
    worker = DirectorySyncWorker(
        directory_store(settings.database_url),
        lambda connection: GraphDirectoryClient(
            connection,
            managed_identity_tenant_id=settings.directory_managed_identity_tenant_id,
            deployment_cloud=settings.directory_deployment_cloud,
        ),
        CredentialCipher.from_settings(settings),
    )
    worker.enqueue_due(connection_id=connection_id)
    result = worker.run_once(
        worker_id=os.environ.get("WEBSITE_INSTANCE_ID", "directory-local")[:128],
        connection_id=connection_id,
    )
    if result:
        logger.info("Directory sync %s advanced to %s", result["id"], result["status"])


def process_user_gateway_authorizations(grant_id: UUID) -> None:
    settings = get_settings()
    if not settings.control_plane_enabled:
        return
    if not settings.database_url or not settings.ledger_table_endpoint:
        raise RuntimeError("User gateway authorization requires its database and ledger")
    repository = create_repository(settings, autocommit=True)
    try:
        with ExitStack() as resources:
            store = ClientGatewayStore(settings.database_url, pool_min_size=0, pool_max_size=2)
            resources.callback(store.close)
            configurations = apim_target_client_config_resolver(repository, settings)
            clients = AzureApimPublisherClientResolver(configurations)
            resources.callback(clients.close)
            projection = GatewayUserGrantProjection(
                settings.ledger_table_endpoint, settings.ledger_table_name, timeout=2,
            )
            resources.enter_context(projection)
            binding = store.gateway_authorization(grant_id)
            jwt_only = binding is not None and binding.get("credential_version", 1) == 2

            def publisher(target_id: UUID) -> UserGatewayPublisher:
                return cast(UserGatewayPublisher, clients.resolve(
                    target_id, include_probe_credentials=jwt_only,
                ).client)

            worker = GatewayUserAuthorizationWorker(
                store, repository, settings, projection, CredentialCipher.from_settings(settings),
                publisher,
            )
            authorized = worker.refresh_authorizations(grant_id=grant_id)
            grant = store.gateway_authorization(grant_id) if authorized else None
            if grant is not None and grant["status"] in {"pending", "provisioning"}:
                initialization = importlib.import_module("bootstrap_storage_route")
                target = configurations.resolve(
                    grant["gateway_profile_id"], include_probe_credentials=True,
                )
                initialization.configure_budget_delegation(
                    repository, target.settings, grant["gateway_profile_id"],
                )
            for _ in range(8):
                result = worker.run_once(_worker_id(), grant_id=grant_id)
                if result is None:
                    break
                logger.info("User gateway authorization %s advanced to %s",
                            result["grant_id"], result["status"])
                if result["status"] == "pending":
                    break
    finally:
        _close_repository(repository)


def publish_gateway_changes(
    publication_id: UUID | None = None, *, bootstrap_target: UUID | None = None,
) -> bool:
    settings = get_settings()
    if not (
        settings.control_plane_enabled
        and settings.gateway_publication_worker_enabled
    ):
        return False
    repository = create_repository(settings, autocommit=True)
    resources = ExitStack()
    try:
        configurations = apim_target_client_config_resolver(repository, settings)
        descriptor = os.environ.get("TURNSTILE_FIXED_BOOTSTRAP_DESCRIPTOR")
        if bootstrap_target is not None and not descriptor:
            raise PolicyCompilationError("Fixed installation descriptor is unavailable")
        if descriptor and publication_id is None:
            initialization = importlib.import_module("bootstrap_storage_route")
            installed = initialization.FixedInstallationDescriptor.model_validate_json(descriptor)
            target_id = installed.registration.gateway_profile_id
            if bootstrap_target is not None and target_id != bootstrap_target:
                raise PolicyCompilationError("Fixed installation event does not match the target")
            recorded = repository.get_gateway_publication(
                uuid5(target_id, "fixed-program-installation"),
            )
            if recorded is None:
                target_config = configurations.resolve(target_id)
                initialization.bootstrap(installed, target_config.settings)
            elif (recorded.get("resource_manifest") or {}).get("installation_request_sha256") != (
                document_digest(installed.model_dump(mode="json"))
            ):
                raise PolicyCompilationError("Fixed installation descriptor changed")
            if (settings.budget_delegation_trust.get(target_id) is not None
                or settings.client_gateway_enabled) and any(
                profile.get("enabled") for profile in repository.get_gateway_profiles([target_id])
            ):
                target_config = configurations.resolve(target_id)
                initialization.configure_budget_delegation(
                    repository, target_config.settings, target_id,
                )
                if target_config.settings.ledger_table_endpoint:
                    from turnstile_core.integrations.router_table_projection import (
                        RouterTableProjector,
                    )

                    RouterTableProjector(
                        target_config.settings.ledger_table_endpoint,
                        target_config.settings.ledger_table_name,
                    ).sync_all_published_routers(repository, gateway_profile_id=target_id)
            if bootstrap_target is not None:
                return True
        publisher = AzureApimPublisherClientResolver(configurations)
        cipher = CredentialCipher.from_settings(settings)
        client = resources.enter_context(httpx.Client(timeout=10.0, follow_redirects=False))
        ledger: AtomicTableLedger | None = None
        routes = FixedRoutePublisherFactory(
            repository, configurations,
            active_fence=lambda target: _publication_budget_configuration(
            target, repository, settings, ledger=ledger,
            ),
            availability_projector=lambda model_id: _project_model_availability(
                repository, settings, model_id,
            ),
            cipher=cipher,
            client=client,
        )
        if settings.ledger_table_endpoint:
            ledger = resources.enter_context(AtomicTableLedger(
                settings.ledger_table_endpoint, settings.ledger_table_name,
                client=client, token_provider=routes._tokens, timeout=2,
            ))
        worker_id = _worker_id()
        policy_path = Path(
            os.environ.get(
                "CONTROL_PLANE_PARENT_POLICY_PATH",
                "policies/foundry-finops-policy.xml",
            )
        )
        processed = False
        if not policy_path.is_file():
            if publication_id is not None:
                raise PolicyCompilationError("Gateway publication parent policy is unavailable")
            logger.error("Gateway publication skipped: parent policy baseline is unavailable")
        else:
            worker = GatewayPublicationWorker(
                repository,
                publisher,
                policy_path.read_text(encoding="utf-8"),
                ApimPolicyCompiler(settings.apim_probe_subscription_id),
                cipher,
                chat_completions_operation_id=settings.apim_chat_completions_operation_id,
                responses_operation_id=settings.apim_responses_operation_id,
                responses_compact_operation_id=settings.apim_responses_compact_operation_id,
                messages_operation_id=settings.apim_messages_operation_id,
                count_tokens_operation_id=settings.apim_count_tokens_operation_id,
                models_operation_id=settings.apim_models_operation_id,
                parent_policy_overrides=_parent_policy_overrides(policy_path, repository),
                budget_configuration=lambda target: _publication_budget_configuration(
                    target, repository, settings, ledger=ledger,
                ),
                probe_request_limits=settings.control_plane_probe_request_limits,
                availability_projector=lambda model_id: _project_model_availability(
                    repository, settings, model_id,
                ),
                route_configuration_executor=RouteConfigurationExecutor(
                    repository, routes.resolve, prepare=routes.prepare,
                    promote_program=routes.promote_program, remove_model=routes.remove_model,
                ),
            )
            preparation_deadline = monotonic() + 60
            for _ in range(32):
                result = worker.run_once(
                    worker_id=worker_id,
                    lease_seconds=settings.control_plane_lease_seconds,
                    max_attempts=settings.control_plane_max_attempts,
                    **({"publication_id": publication_id} if publication_id else {}),
                )
                if result is None:
                    break
                processed = True
                logger.info(
                    "Gateway publication %s advanced to %s",
                    result.id,
                    result.status.value,
                )
                if result.status.value == "failed":
                    logger.warning(
                        "Gateway publication %s failed: error_code=%s error_message=%r",
                        result.id,
                        result.error_code,
                        result.error_message,
                    )
                if (
                    ledger is not None and result.status.value == "active"
                    and result.publication_kind.value == "model_add"
                ):
                    # Activation creates the model row; budget scopes may already be seeded.
                    try:
                        initialize_model_prices(repository, ledger, datetime.now(UTC))
                    except Exception as error:
                        logger.warning(
                            "Model price projection pending after publication %s error_type=%s",
                            result.id,
                            type(error).__name__,
                        )
                route_configuration = result.resource_manifest.get("route_configuration")
                model_removal = "model_route_removal" in result.resource_manifest
                has_route_progress = (
                    isinstance(route_configuration, dict)
                    or model_removal
                    or any(
                        field in result.resource_manifest
                        for field in (
                            "route_preparation",
                            "route_credentials",
                            "route_dependencies",
                        )
                    )
                )
                advancing = {"queued", "validating", "provisioning", "building_revision"}
                if (
                    has_route_progress
                    and "fixed_route_migration" not in result.resource_manifest
                ):
                    advancing |= {"verifying", "promoting"}
                if (result.status.value not in advancing
                    or not has_route_progress
                    or result.resource_manifest.get("route_last_progress_attempt")
                    != result.attempt_count or monotonic() >= preparation_deadline):
                    break
    finally:
        resources.close()
        _close_repository(repository)
    return processed


def process_gateway_release_operations(operation_id: UUID | None = None) -> bool:
    settings = get_settings()
    if not (
        settings.control_plane_enabled
        and settings.gateway_release_worker_enabled
    ):
        return False
    repository = create_repository(settings)
    try:
        client_config_resolver = apim_target_client_config_resolver(repository, settings)
        publisher = AzureApimPublisherClientResolver(client_config_resolver)
        cipher = CredentialCipher.from_settings(settings)
        routes = FixedRoutePublisherFactory(
            repository, client_config_resolver,
            active_fence=lambda target: _publication_budget_configuration(
                target, repository, settings,
            ),
            availability_projector=lambda model_id: _project_model_availability(
                repository, settings, model_id,
            ),
            cipher=cipher,
        )
        worker_id = _worker_id()

        def project_application(gateway_id: UUID, application_id: UUID) -> None:
            assert settings.ledger_table_endpoint is not None
            with AtomicTableLedger(
                settings.ledger_table_endpoint, settings.ledger_table_name
            ) as store:
                prepare_application_ledger(repository, store, gateway_id, application_id)
                budget = repository.get_effective_gateway_application_budget(
                    application_id, datetime.now(UTC).date().replace(day=1),
                )
                usd_budget = budget is not None and budget.get("budget_mode") == "usd"
                if usd_budget and not settings.budget_execution_enabled:
                    raise RuntimeError("USD subscription creation requires budget execution")
                if settings.budget_execution_enabled:
                    if not isinstance(repository, BudgetScopeRepository):
                        raise RuntimeError("Application execution needs a durable repository")
                    prepared = BudgetScopeService(repository, store).prepare(
                        application_id=application_id, gateway_profile_id=gateway_id,
                    )
                    if usd_budget and prepared == 0:
                        raise RuntimeError("USD subscription execution scope is not ready")

        def project_rate_limit(application_id: UUID) -> int | None:
            assert settings.ledger_table_endpoint is not None
            with AtomicTableLedger(
                settings.ledger_table_endpoint, settings.ledger_table_name,
            ) as store:
                return project_application_rate_limit(repository, store, application_id)

        policy_path = Path(os.environ.get(
            "CONTROL_PLANE_PARENT_POLICY_PATH", "policies/foundry-finops-policy.xml",
        ))
        parent_policy = policy_path.read_text(encoding="utf-8") if policy_path.is_file() else None
        parent_overrides = _parent_policy_overrides(policy_path, repository)

        def enroll_gateway(
            inventory: ApimTargetArmInventory, client: ApimPublisherClient,
            before_write: Callable[[], None],
        ) -> tuple[str, ...]:
            return _enroll_gateway_protocol(
                inventory, client, repository, settings,
                parent_overrides.get(inventory.gateway_profile_id, parent_policy),
                before_write,
            )

        release_worker = GatewayReleaseOperationWorker(
            repository,
            publisher,
            GatewayReleaseRetentionPolicy(
                retained_count=settings.gateway_release_retention_count,
                retained_days=settings.gateway_release_retention_days,
                failed_retained_days=settings.gateway_failed_release_retention_days,
                protected_labels=settings.gateway_release_protected_labels,
            ),
            application_default_token_limit=(
                settings.gateway_application_default_monthly_token_limit
            ),
            application_default_tokens_per_minute=(
                settings.gateway_application_default_tokens_per_minute
            ),
            cipher=cipher,
            parent_policy=parent_policy,
            parent_policy_overrides=parent_overrides,
            availability_projector=lambda model_id: _project_model_availability(
                repository, settings, model_id,
            ),
            application_projector=(
                project_application
                if settings.gateway_application_provisioning_enabled
                and settings.ledger_table_endpoint
                else None
            ),
            application_rate_limit_projector=(
                project_rate_limit if settings.ledger_table_endpoint else None
            ),
            onboarding_handler=(
                build_apim_onboarding_service(repository, settings).advance
                if getattr(settings, "apim_target_registry_enabled", False) else None
            ),
            gateway_protocol_enrollment=(
                enroll_gateway if getattr(settings, "budget_execution_enabled", False) else None
            ),
            self_hosted_gateway_provisioning_enabled=settings.self_hosted_gateway_provisioning_enabled,
            gateway_management_client_resolver=AzureApimGatewayManagementClientResolver(
                client_config_resolver,
            ) if settings.self_hosted_gateway_provisioning_enabled else None,
            probe_request_limits=settings.control_plane_probe_request_limits,
            route_integrity_verifier=routes.inspect_integrity,
        )
        processed = False
        previous_progress = None
        preparation_deadline = monotonic() + 60
        for _ in range(32):
            operation = release_worker.run_once(
                worker_id=worker_id,
                lease_seconds=settings.control_plane_lease_seconds,
                max_attempts=settings.control_plane_max_attempts,
                **({"operation_id": operation_id} if operation_id else {}),
            )
            if operation is None:
                break
            processed = True
            logger.info(
                "Gateway release operation %s advanced to %s",
                operation.id,
                operation.status.value,
            )
            if (
                operation_id is None or not (
                    operation.operation_kind == "integrity_check"
                    or (operation.operation_kind == "rollback"
                        and "route_integrity_attempt" in operation.checkpoint)
                )
                or operation.status.value not in {"queued", "validating_dependencies"}
                or operation.error_code or monotonic() >= preparation_deadline
            ):
                break
            progress = (operation.status.value, operation.checkpoint)
            if progress == previous_progress:
                break
            previous_progress = progress
    finally:
        _close_repository(repository)
    return processed
