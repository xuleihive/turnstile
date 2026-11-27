from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import cast
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4
from xml.etree import ElementTree

import httpx
import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from backend.services.publisher_delivery import (
    _relay,
    _send_pending,
    publisher_delivery,
    submit_model_availability,
)
from tests.backend.model_platform.test_gateway_targets import target
from tests.backend.persistence.test_price_sync_concurrency import (
    pricing_postgres as pricing_postgres,
)
from turnstile_core.config import Settings
from turnstile_core.domain.model_availability import (
    ModelAvailabilityCommand,
    ModelAvailabilityConflict,
    ModelAvailabilityCoverage,
    ModelAvailabilityTargetResult,
    ModelAvailabilityUnavailable,
)
from turnstile_core.integrations.publisher_queue import PublisherQueue, PublisherWork
from turnstile_core.persistence.pool_health import CONNECTION_HEALTH
from turnstile_core.persistence.repository import PostgreSqlOpsDbProxy


def test_publisher_queue_uses_scoped_storage_origin_and_exact_delayed_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subject = UUID(int=79)
    requests: list[httpx.Request] = []

    def send(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.host == "unitstore.queue.core.windows.net"
        assert request.url.path == "/publisher-work/messages"
        assert request.url.params["visibilitytimeout"] == "30"
        assert request.url.params["messagettl"] == "-1"
        assert request.headers["authorization"] == "Bearer unit-token"
        envelope = ElementTree.fromstring(request.content).findtext("MessageText")
        assert envelope is not None
        assert PublisherWork.model_validate_json(base64.b64decode(envelope)) == PublisherWork(
            kind="availability", work_id=subject,
        )
        return httpx.Response(201)

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        queue = PublisherQueue("https://unitstore.queue.core.windows.net/", client)
        obtain = Mock(return_value="unit-token")
        monkeypatch.setattr(queue._tokens, "token", obtain)
        queue.send(PublisherWork(kind="availability", work_id=subject), delay_seconds=30)
        obtain.assert_called_once_with("https://storage.azure.com/")
        with pytest.raises(ValueError, match="Azure Storage HTTPS service origin"):
            PublisherQueue("https://unitstore.queue.core.windows.net.invalid", client)
    assert len(requests) == 1


def test_partially_configured_publisher_delivery_cannot_start() -> None:
    async def start() -> None:
        settings = Settings.model_construct(
            publisher_queue_origin="https://unitstore.queue.core.windows.net/",
        )
        async with publisher_delivery(settings):
            pytest.fail("Incomplete delivery setup was accepted")

    with pytest.raises(RuntimeError, match="Publisher delivery requires"):
        asyncio.run(start())


def test_publisher_listener_uses_the_api_postgres_connection_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = "postgresql://nobody@127.0.0.1:1/unit"
    connect = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_relay(database_url, Mock(), None))

    connect.assert_awaited_once()
    call = connect.await_args
    assert call is not None
    conninfo, = call.args
    options = dict(call.kwargs)
    assert options.pop("autocommit") is True
    assert options.pop("row_factory") is psycopg.rows.tuple_row
    assert conninfo_to_dict(conninfo, **options) == conninfo_to_dict(
        database_url, **{name: str(value) for name, value in CONNECTION_HEALTH.items()},
    )


@pytest.mark.parametrize("bootstrap_target,installed", [
    (UUID(int=79), False), (UUID(int=79), True), (None, True),
])
def test_publisher_relay_requests_program_sync_once_per_api_start(
    monkeypatch: pytest.MonkeyPatch, bootstrap_target: UUID | None, installed: bool,
) -> None:
    pending: dict[UUID, PublisherWork] = {}
    sent: list[PublisherWork] = []
    installed_state = installed
    drains = 0

    async def execute(statement: str, parameters: tuple[UUID, ...] = ()) -> Mock:
        if statement.lstrip().startswith("INSERT INTO publisher_work_delivery"):
            subject, = parameters
            pending.setdefault(subject, PublisherWork(kind="bootstrap", work_id=subject))
        return Mock(fetchone=AsyncMock(return_value=(1,) if installed_state else None))

    async def drain(_: psycopg.AsyncConnection, __: PublisherQueue) -> None:
        nonlocal installed_state, drains
        sent.extend(pending.values())
        pending.clear()
        installed_state = True
        drains += 1
        if drains == 1:
            raise psycopg.OperationalError("Unit reconnect after delivery")
        raise asyncio.CancelledError

    connections = [AsyncMock(spec=psycopg.AsyncConnection) for _ in range(2)]
    for connection in connections:
        connection.__aenter__.return_value = connection
        connection.execute.side_effect = execute
    connect = AsyncMock(side_effect=connections)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)
    monkeypatch.setattr("backend.services.publisher_delivery._send_pending", drain)
    monkeypatch.setattr("backend.services.publisher_delivery.asyncio.sleep", AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_relay("postgresql://nobody@127.0.0.1:1/unit", Mock(), bootstrap_target))

    assert connect.await_count == 2
    assert sent == (
        [PublisherWork(kind="bootstrap", work_id=bootstrap_target)]
        if bootstrap_target is not None else []
    )


def test_publisher_relays_drain_work_with_a_stale_listener_lock(
    pricing_postgres: tuple[str, Event], monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url, _ = pricing_postgres
    subjects = (UUID(int=75), UUID(int=76))
    sent: list[PublisherWork] = []

    def send(work: PublisherWork, delay: int) -> None:
        assert delay == 0
        sent.append(work)

    async def run() -> None:
        drained: asyncio.Queue[None] = asyncio.Queue()

        async def observe_drain(
            connection: psycopg.AsyncConnection, queue: PublisherQueue,
        ) -> None:
            await _send_pending(connection, queue)
            drained.put_nowait(None)

        monkeypatch.setattr("backend.services.publisher_delivery._send_pending", observe_drain)
        async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as owner:
            await owner.execute("SELECT pg_advisory_lock(16249, 64019)")
            await owner.execute(
                "INSERT INTO publisher_work_delivery VALUES ('release', %s, now())", (subjects[0],),
            )
            queue = Mock(send=send)
            relays = [asyncio.create_task(_relay(database_url, queue, None)) for _ in subjects]
            try:
                for _ in relays:
                    await asyncio.wait_for(drained.get(), 5)
                assert sent == [PublisherWork(kind="release", work_id=subjects[0])]
                async with owner.transaction():
                    await owner.execute(
                        "INSERT INTO publisher_work_delivery VALUES ('release', %s, now())",
                        (subjects[1],),
                    )
                    await owner.execute("SELECT pg_notify('turnstile_publisher_work', '')")
                for _ in relays:
                    await asyncio.wait_for(drained.get(), 5)
                assert sent == [
                    PublisherWork(kind="release", work_id=subject) for subject in subjects
                ]
                pending = await owner.execute("SELECT count(*) FROM publisher_work_delivery")
                assert await pending.fetchone() == (0,)
            finally:
                for relay in relays:
                    relay.cancel()
                await asyncio.gather(*relays, return_exceptions=True)

    asyncio.run(run())


def test_relay_delivers_other_work_without_direct_projection_and_wakes_for_native_recheck(
    pricing_postgres: tuple[str, Event], monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url, _ = pricing_postgres
    available, release, gateway = uuid4(), uuid4(), uuid4()
    direct = Mock(side_effect=RuntimeError("Projection service unavailable"))
    monkeypatch.setattr("backend.services.publisher_delivery.prepare_model_availability", direct)

    async def run() -> None:
        loop = asyncio.get_running_loop()
        sent: asyncio.Queue[tuple[PublisherWork, int]] = asyncio.Queue()
        queue = Mock(send=lambda work, delay: loop.call_soon_threadsafe(
            sent.put_nowait, (work, delay),
        ))
        monkeypatch.setattr("backend.services.publisher_delivery.PublisherQueue", Mock(
            return_value=queue,
        ))
        settings = Settings.model_construct(
            database_url=database_url, publisher_queue_origin="https://unit.queue.core.windows.net",
            publisher_api_origin="https://unit.azurewebsites.net",
            publisher_availability_key=SecretStr("unit-only-key"),
        )
        async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as db:
            await db.execute(
                """INSERT INTO publisher_work_delivery VALUES
                       ('availability', %s, now() - interval '1 second'),
                       ('release', %s, now()),
                       ('native_gateway', %s, now() + interval '30 seconds')""",
                (available, release, gateway),
            )
            try:
                async with publisher_delivery(settings):
                    for kind, work_id in (("availability", available), ("release", release)):
                        work, delay = await asyncio.wait_for(sent.get(), 3)
                        assert (work.kind, work.work_id, delay) == (kind, work_id, 0)
                    pending = await db.execute(
                        "SELECT available_at > now() FROM publisher_work_delivery WHERE work_id=%s",
                        (gateway,),
                    )
                    assert await pending.fetchone() == (True,)
                    await db.execute(
                        """UPDATE publisher_work_delivery
                           SET available_at=now() + interval '200 milliseconds' WHERE work_id=%s""",
                        (gateway,),
                    )
                    await db.execute("SELECT pg_notify('turnstile_publisher_work', '')")
                    work, delay = await asyncio.wait_for(sent.get(), 3)
                    assert (work.kind, work.work_id, delay) == ("native_gateway", gateway, 0)
                    direct.assert_not_called()
            finally:
                await db.execute("DELETE FROM publisher_work_delivery WHERE work_id=ANY(%s)",
                                 ([available, release, gateway],))

    asyncio.run(run())


@pytest.mark.parametrize(("progress", "error", "delay"), [
    (True, None, 0), (False, None, 30), (False, "temporary", 30),
])
def test_postgres_rollback_delivery_delays_only_stalled_slices(
    pricing_postgres: tuple[str, Event], progress: bool, error: str | None, delay: int,
) -> None:
    info, _ = pricing_postgres
    gateway, operation = uuid4(), uuid4()
    with psycopg.connect(info) as db, db.transaction(force_rollback=True):
        db.execute("INSERT INTO gateway_profile (id, name, implementation) VALUES (%s,%s,'apim')",
                   (gateway, str(gateway)))
        db.execute(
            """INSERT INTO gateway_release_operation
                   (id, gateway_profile_id, operation_kind, status, lease_owner, lease_expires_at,
                    attempt_count, checkpoint, created_by)
               VALUES (%s,%s,'rollback','validating_dependencies','worker',now(),2,%s,'owner')""",
            (operation, gateway, Jsonb({"route_integrity_attempt": 1})),
        )
        db.execute(
            """UPDATE gateway_release_operation
               SET status='validating_dependencies', lease_owner=NULL, lease_expires_at=NULL,
                   checkpoint=%s, error_code=%s WHERE id=%s""",
            (Jsonb({"route_integrity_attempt": 2 if progress else 1}), error, operation),
        )
        assert db.execute(
            "SELECT available_at - now() FROM publisher_work_delivery WHERE work_id=%s",
            (operation,),
        ).fetchone() == (timedelta(seconds=delay),)


def test_postgres_publication_retry_due_is_retained_by_delivery(
    pricing_postgres: tuple[str, Event], monkeypatch: pytest.MonkeyPatch,
) -> None:
    info, _ = pricing_postgres
    repository = PostgreSqlOpsDbProxy(info)
    gateway, publication = uuid4(), uuid4()
    try:
        with psycopg.connect(info, row_factory=dict_row) as db, db.transaction(force_rollback=True):
            monkeypatch.setattr(repository, "_connection", lambda: nullcontext(db))
            db.execute("INSERT INTO gateway_profile (id,name,implementation) VALUES (%s,%s,'apim')",
                       (gateway, str(gateway)))
            db.execute(
                """INSERT INTO gateway_publication
                       (id,gateway_profile_id,generation,desired_spec,desired_spec_sha256,status,
                        created_by)
                   VALUES (%s,%s,1,'{}',%s,'validating','owner')""",
                (publication, gateway, "a" * 64),
            )
            db.execute(
                """INSERT INTO gateway_publication_outbox
                       (publication_id,status,lease_owner,lease_expires_at)
                   VALUES (%s,'leased','worker',now() + interval '1 minute')""",
                (publication,),
            )
            assert repository.transition_gateway_publication(
                publication, "validating", "validating", {"error_code": "Transient"}, "worker",
            )
            row = db.execute(
                """SELECT outbox.available_at - now() AS retry_delay,
                          delivery.available_at = outbox.available_at AS same_due
                   FROM gateway_publication_outbox outbox JOIN publisher_work_delivery delivery
                       ON delivery.work_id = outbox.publication_id
                   WHERE outbox.publication_id=%s AND delivery.kind='publication'""",
                (publication,),
            ).fetchone()
            assert row == {"retry_delay": timedelta(seconds=10), "same_due": True}
    finally:
        repository.close()


def test_postgres_successful_connectivity_probe_brings_native_recheck_forward(
    pricing_postgres: tuple[str, Event], monkeypatch: pytest.MonkeyPatch,
) -> None:
    info, _ = pricing_postgres
    repository = PostgreSqlOpsDbProxy(info)
    gateway, deployment = uuid4(), uuid4()
    try:
        with psycopg.connect(info, row_factory=dict_row) as db, db.transaction(force_rollback=True):
            monkeypatch.setattr(repository, "_connection", lambda: nullcontext(db))
            db.execute("INSERT INTO gateway_profile (id,name,implementation) VALUES (%s,%s,'apim')",
                       (gateway, str(gateway)))
            repository.upsert_apim_target(target(gateway_profile_id=gateway))
            db.execute(
                """INSERT INTO gateway_deployment
                   (id,apim_target_id,native_gateway_id,kind,display_name,endpoint_url,hosting_mode,
                    lifecycle_ownership,declared_state,last_arm_sync_at)
                   VALUES (%s,%s,'unit-native','self_hosted','Unit','https://unit.example','docker',
                       'customer','present',now())""",
                (deployment, gateway),
            )
            db.execute(
                "UPDATE publisher_work_delivery SET available_at=now() + interval '30 seconds' "
                "WHERE work_id=%s", (deployment,),
            )
            for state, expected in (("unreachable", timedelta(seconds=30)),
                                    ("reachable", timedelta())):
                db.execute(
                    "UPDATE gateway_deployment SET reachability_state=%s, "
                    "last_probe_at=clock_timestamp() WHERE id=%s", (state, deployment),
                )
                assert db.execute(
                    "SELECT available_at-now() AS delay FROM publisher_work_delivery "
                    "WHERE work_id=%s", (deployment,),
                ).fetchone() == {"delay": expected}
    finally:
        repository.close()


def test_published_model_readback_tracks_initialization_without_unlocking_new_topology(
    pricing_postgres: tuple[str, Event], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from backend.api import app
    from backend.http import service_dependencies
    from backend.http.dependencies import get_repository
    from backend.http.session import get_auth_store
    from tests.platform.api.api_support import MEMBER_SESSION, OWNER_SESSION, StubAuthStore

    client = TestClient(app)
    info, _ = pricing_postgres
    gateway, provider, runtime, old, new, deployment = (uuid4() for _ in range(6))
    repository = PostgreSqlOpsDbProxy(info)
    try:
        with psycopg.connect(info, autocommit=True) as db:
            db.execute(
                """INSERT INTO gateway_profile (id,name,implementation,base_url)
                   VALUES (%s,%s,'apim','https://unit.example')""", (gateway, str(gateway)),
            )
            repository.upsert_apim_target(target(gateway_profile_id=gateway))
            db.execute(
                """INSERT INTO model_provider (id,name,provider_kind)
                   VALUES (%s,%s,'openai_compatible')""",
                (provider, str(provider)),
            )
            db.execute(
                """INSERT INTO model_runtime (id,provider_id,name,runtime_kind,gateway_profile_id)
                   VALUES (%s,%s,%s,'openai_compatible',%s)""",
                (runtime, provider, str(runtime), gateway),
            )

            def insert_model(model_id: UUID) -> None:
                db.execute(
                    """INSERT INTO managed_model (id,provider_id,runtime_id,model_key,display_name)
                       VALUES (%s,%s,%s,%s,'Unit model')""",
                    (model_id, provider, runtime, str(model_id)),
                )

            insert_model(old)
            db.execute(
                """UPDATE model_availability_identity
                   SET effective_revision=revision, effective_enabled=true, verified_at=now()
                   WHERE model_id=%s""", (old,),
            )
            before = repository.get_model_availability_inventory(old)[gateway]
            moment = datetime.now(UTC)
            coverage = ModelAvailabilityCoverage(
                target_id=gateway, inventory_digest=before, policy_digest="d" * 64,
                serving_surfaces=("managed/unit",), verified_surfaces=("managed/unit",),
                verified_at=moment, expires_at=moment + timedelta(seconds=120),
            )
            assert repository.save_model_availability_coverage(coverage)
            db.execute(
                """INSERT INTO gateway_publication
                       (gateway_profile_id,generation,desired_spec,desired_spec_sha256,status,
                        created_by,publication_kind)
                   VALUES (%s,1,'{}',%s,'active','owner','model_add')""", (gateway, "a" * 64),
            )
            insert_model(new)
            current = repository.get_model_availability_inventory(new)[gateway]
            assert current != before
            settings = Settings(
                publisher_api_origin="https://unit.azurewebsites.net",
                publisher_availability_key=SecretStr("unit-only-key"),
            )
            monkeypatch.setattr(service_dependencies, "get_settings", lambda: settings)
            prepare = Mock()
            monkeypatch.setattr(service_dependencies, "prepare_model_availability", prepare)
            path = "/api/v1/model-management/model-availability"

            def read() -> dict[str, dict[str, object]]:
                with patch.dict(app.dependency_overrides, {
                    get_repository: lambda: repository, get_auth_store: StubAuthStore,
                }):
                    response = client.get(path, headers={
                        "Authorization": f"Bearer {OWNER_SESSION}",
                    })
                assert response.status_code == 200
                assert response.headers["Cache-Control"] == "no-store"
                return {item["model_id"]: item for item in response.json()["items"]}

            items = read()
            assert items[str(old)]["command_ready"] is True
            pending = items[str(new)]
            assert (pending["status"], pending["reason"], pending["command_ready"],
                    pending["operation"]) == ("pending", None, False, None)

            assert repository.save_model_availability_coverage(
                coverage.model_copy(update={"inventory_digest": current}),
            )
            state = repository.get_model_availability_state(new)
            assert state is not None
            assert repository.claim_model_availability_task("worker", 180, model_id=new)
            result = ModelAvailabilityTargetResult(
                target_id=gateway, inventory_digest=current, policy_digest=coverage.policy_digest,
                status="verified", verified_at=moment, observed_enabled=state.enabled,
                observed_revision=state.revision,
            )
            assert repository.finish_model_availability_task(
                new, state.revision, "worker", state, [result], None,
            )
            initialized = read()[str(new)]
            assert (initialized["status"], initialized["command_ready"]) == ("succeeded", True)

            db.execute(
                """INSERT INTO gateway_deployment
                   (id,apim_target_id,native_gateway_id,kind,display_name,endpoint_url,hosting_mode,
                    lifecycle_ownership,declared_state,last_arm_sync_at)
                   VALUES (%s,%s,'new-node','self_hosted','Unit','https://node.example','docker',
                       'customer','present',now())""", (deployment, gateway),
            )
            third = uuid4()
            insert_model(third)
            unknown = read()[str(third)]
            assert unknown["reason"] == "model_availability_capability_unverified"
            assert unknown["command_ready"] is False
            with patch.dict(app.dependency_overrides, {
                get_repository: lambda: repository, get_auth_store: StubAuthStore,
            }):
                denied = client.get(path, headers={"Authorization": f"Bearer {MEMBER_SESSION}"})
            assert denied.status_code == 403
            prepare.assert_not_called()
    finally:
        client.close()
        repository.close()


@pytest.mark.parametrize("kind", ["initial", "tombstone", "unscoped", "command"])
def test_postgres_exhausted_projection_waits_for_verified_target_coverage(
    pricing_postgres: tuple[str, Event], monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    info, _ = pricing_postgres
    gateway, provider, runtime, model, command = (uuid4() for _ in range(5))
    repository = PostgreSqlOpsDbProxy(info)
    try:
        with psycopg.connect(info, row_factory=dict_row) as db, db.transaction(force_rollback=True):
            monkeypatch.setattr(repository, "_connection", lambda: nullcontext(db))
            db.execute(
                """INSERT INTO gateway_profile (id,name,implementation,base_url)
                   VALUES (%s,%s,'apim','https://unit.example')""",
                (gateway, str(gateway)),
            )
            db.execute(
                """INSERT INTO model_provider (id,name,provider_kind)
                   VALUES (%s,%s,'openai_compatible')""", (provider, str(provider)),
            )
            db.execute(
                """INSERT INTO model_runtime (id,provider_id,name,runtime_kind,gateway_profile_id)
                   VALUES (%s,%s,%s,'openai_compatible',%s)""",
                (runtime, provider, str(runtime), None if kind == "unscoped" else gateway),
            )
            db.execute(
                """INSERT INTO managed_model (id,provider_id,runtime_id,model_key,display_name)
                   VALUES (%s,%s,%s,%s,'Unit model')""", (model, provider, runtime, str(model)),
            )
            if kind == "tombstone":
                db.execute("DELETE FROM managed_model WHERE id=%s", (model,))
                db.execute(
                    """INSERT INTO gateway_publication
                           (gateway_profile_id,generation,desired_spec,desired_spec_sha256,status,
                            created_by,publication_kind)
                       VALUES (%s,1,%s,%s,'active','owner','model_remove')""",
                    (gateway, Jsonb({"removed_models": [{"model_id": str(model)}]}), "a" * 64),
                )
            elif kind == "command":
                db.execute(
                    """INSERT INTO model_availability_operation
                           (id,model_id,idempotency_key,expected_revision,desired_revision,
                            desired_enabled,created_by,targets)
                       VALUES (%s,%s,%s,1,2,true,'owner','[]')""", (command, model, uuid4()),
                )
                db.execute("UPDATE model_availability_identity SET revision=2 WHERE model_id=%s",
                           (model,))
                db.execute(
                    "UPDATE model_availability_task SET operation_id=%s, revision=2 "
                    "WHERE model_id=%s", (command, model),
                )
            db.execute("DELETE FROM publisher_work_delivery WHERE work_id=%s", (model,))
            db.execute("UPDATE model_availability_task SET attempt_count=29 WHERE model_id=%s",
                       (model,))
            job = repository.claim_model_availability_task("worker", 180, model_id=model)
            assert job is not None and job["attempt_count"] == 30
            assert repository.finish_model_availability_task(
                model, job["revision"], "worker", None, (), "model_availability_unavailable",
            )
            assert db.execute(
                "SELECT 1 FROM publisher_work_delivery WHERE kind='availability' AND work_id=%s",
                (model,),
            ).fetchone() is None
            db.execute("UPDATE model_availability_task SET available_at=now() WHERE model_id=%s",
                       (model,))
            for _ in range(3):
                assert repository.claim_model_availability_task("duplicate", 180, model_id=model) \
                    is None
            audit = "SELECT event FROM model_availability_audit WHERE model_id=%s ORDER BY id"
            original_audit = db.execute(audit, (model,)).fetchall()
            assert original_audit[-1] == {"event": "failed"}
            recovery = db.execute(
                """SELECT available_at-now() AS delay FROM model_availability_target_recovery
                   WHERE target_id=%s""", (gateway,),
            ).fetchone()
            if kind in {"initial", "tombstone"}:
                assert recovery == {"delay": timedelta(minutes=5)}
                for _ in range(3):
                    db.execute(
                        "UPDATE model_availability_target_recovery SET dispatched=true "
                        "WHERE target_id=%s", (gateway,),
                    )
                    claimed = repository.claim_model_availability_target_recovery(gateway)
                    assert claimed is not None and claimed[1] == {model: job["revision"]}
                    assert repository.claim_model_availability_target_recovery(gateway) is None
                assert db.execute(audit, (model,)).fetchall() == original_audit
                assert db.execute(
                    "SELECT attempt_count FROM model_availability_task WHERE model_id=%s",
                    (model,),
                ).fetchone() == {"attempt_count": 30}
                digest = repository.get_model_availability_inventory(model)[gateway]
                moment = datetime.now(UTC)
                coverage = ModelAvailabilityCoverage(
                    target_id=gateway, inventory_digest=digest, policy_digest="d" * 64,
                    serving_surfaces=("managed/unit",), verified_surfaces=("managed/unit",),
                    verified_at=moment, expires_at=moment + timedelta(seconds=120),
                )
                assert repository.save_model_availability_coverage(coverage)
                assert repository.save_model_availability_coverage(coverage)
                repository.finish_model_availability_target_recovery(coverage)
                assert db.execute(
                    "SELECT 1 FROM model_availability_target_recovery WHERE target_id=%s",
                    (gateway,),
                ).fetchone() is None
                assert db.execute(audit, (model,)).fetchall() == [
                    *original_audit, {"event": "initialization_recovery"},
                ]
                recovered = repository.claim_model_availability_task("resume", 180, model_id=model)
                assert recovered is not None and recovered["attempt_count"] == 31
                assert recovered["revision"] == job["revision"]
                state = repository.get_model_availability_state(model)
                assert state is not None
                result = ModelAvailabilityTargetResult(
                    target_id=gateway, inventory_digest=digest,
                    policy_digest=coverage.policy_digest,
                    status="verified", verified_at=moment, observed_enabled=state.enabled,
                    observed_revision=state.revision,
                )
                assert repository.finish_model_availability_task(
                    model, state.revision, "resume", state, [result], None,
                )
                assert db.execute(audit, (model,)).fetchall()[-1] == {"event": "succeeded"}
            else:
                assert recovery is None
                assert repository.claim_model_availability_target_recovery(gateway) is None
    finally:
        repository.close()


def test_target_recheck_dispatch_waits_for_due_time_and_queue_ack(
    pricing_postgres: tuple[str, Event],
) -> None:
    from backend.services.publisher_delivery import _send_due_availability_rechecks

    info, _ = pricing_postgres
    gateway = uuid4()

    async def run() -> None:
        async with await psycopg.AsyncConnection.connect(info) as db, \
                db.transaction(force_rollback=True):
            await db.execute(
                "INSERT INTO gateway_profile (id,name,implementation) VALUES (%s,%s,'apim')",
                (gateway, str(gateway)),
            )
            await db.execute(
                """INSERT INTO model_availability_target_recovery (target_id,available_at)
                   VALUES (%s,now() + interval '5 minutes')""", (gateway,),
            )
            sender = Mock(side_effect=httpx.ConnectError("Queue unavailable"))
            queue = Mock(send=sender)
            await _send_due_availability_rechecks(db, queue)
            sender.assert_not_called()
            await db.execute(
                """UPDATE model_availability_target_recovery SET available_at=now()
                   WHERE target_id=%s""",
                (gateway,),
            )
            with pytest.raises(httpx.ConnectError):
                await _send_due_availability_rechecks(db, queue)
            pending = await db.execute(
                "SELECT dispatched FROM model_availability_target_recovery WHERE target_id=%s",
                (gateway,),
            )
            assert await pending.fetchone() == (False,)
            sender.side_effect = None
            sender.reset_mock()
            await _send_due_availability_rechecks(db, queue)
            await _send_due_availability_rechecks(db, queue)
            sender.assert_called_once_with(
                PublisherWork(kind="availability_target", work_id=gateway),
            )
            receipt = await db.execute(
                """SELECT dispatched, available_at > now() + interval '4 minutes'
                   FROM model_availability_target_recovery WHERE target_id=%s""", (gateway,),
            )
            assert await receipt.fetchone() == (True, True)

    asyncio.run(run())


@pytest.mark.parametrize("fault", [None, "model", "nonce", "revision", "enabled", "actor",
                                   "invalid", "denied", "timeout", "missing", "conflict"])
def test_remote_availability_submission_preserves_authorized_command_identity(
    monkeypatch: pytest.MonkeyPatch, fault: str | None,
) -> None:
    model_id = UUID(int=75)
    command = ModelAvailabilityCommand(enabled=False, expected_revision=1,
                                       idempotency_key=UUID(int=76))
    now = datetime.now(UTC).isoformat()
    payload = {"id": str(UUID(int=77)), "model_id": str(model_id),
               "idempotency_key": str(command.idempotency_key), "expected_revision": 1,
               "desired_revision": 2, "desired_enabled": False, "created_by": "unit-owner",
               "created_at": now, "updated_at": now}
    changed = {"model": ("model_id", str(UUID(int=78))),
               "nonce": ("idempotency_key", str(UUID(int=79))),
               "revision": ("expected_revision", 2), "enabled": ("desired_enabled", True),
               "actor": ("created_by", "another-owner")}
    if fault in changed:
        field, value = changed[fault]
        payload[field] = value
        if fault == "revision":
            payload["desired_revision"] = 3

    def respond(request: httpx.Request) -> httpx.Response:
        import json

        assert request.url.params["submit"] == "true"
        assert request.headers["x-functions-key"] == "unit-only-key"
        assert json.loads(request.content) == {
            "command": command.model_dump(mode="json"), "actor": "unit-owner",
        }
        if fault == "timeout":
            raise httpx.ReadTimeout("Offline submission timeout", request=request)
        if fault in {"missing", "conflict"}:
            return httpx.Response(404 if fault == "missing" else 409)
        return httpx.Response(403 if fault == "denied" else 202,
                              json={} if fault == "invalid" else payload)

    settings = Settings.model_construct(publisher_api_origin="https://unit.azurewebsites.net",
                                       publisher_availability_key=SecretStr("unit-only-key"))
    constructor = httpx.Client
    factory = Mock(side_effect=lambda **kwargs: constructor(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    monkeypatch.setattr("backend.services.publisher_delivery.httpx.Client", factory)
    if fault in {"missing", "conflict"}:
        with pytest.raises(LookupError if fault == "missing" else ModelAvailabilityConflict):
            submit_model_availability(settings, model_id, command, "unit-owner")
    elif fault:
        with pytest.raises(ModelAvailabilityUnavailable):
            submit_model_availability(settings, model_id, command, "unit-owner")
    else:
        operation = submit_model_availability(settings, model_id, command, "unit-owner")
        assert operation.model_id == model_id
        assert operation.idempotency_key == command.idempotency_key
    factory.assert_called_once_with(timeout=180, follow_redirects=False, trust_env=False)


@pytest.mark.parametrize(("kind", "delay"), [
    ("release", 30), ("availability", 0), ("availability", 30),
])
@pytest.mark.parametrize("delivery_fails", [False, True])
def test_publisher_delivery_only_removes_event_after_queue_acknowledges(
    delivery_fails: bool, kind: str, delay: int,
) -> None:
    subject = UUID(int=75)
    events: list[str] = []
    first, empty = AsyncMock(), AsyncMock()
    first.fetchone.return_value = (kind, subject, delay)
    empty.fetchone.return_value = None

    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        events.append("begin")
        try:
            yield
        except BaseException:
            events.append("rollback")
            raise
        else:
            events.append("commit")

    async def execute(
        statement: str, parameters: tuple[str, UUID] | None = None,
    ) -> AsyncMock | None:
        if statement.startswith("DELETE"):
            assert parameters == (kind, subject)
            events.append("delete")
            return None
        return empty if "delete" in events else first

    def send(work: PublisherWork, actual_delay: int) -> None:
        assert work.kind == kind and work.work_id == subject
        assert actual_delay == delay
        events.append("send")
        if delivery_fails:
            raise httpx.ConnectError("Queue unavailable")

    connection = cast(psycopg.AsyncConnection, Mock(transaction=transaction, execute=execute))
    if delivery_fails:
        with pytest.raises(httpx.ConnectError):
            asyncio.run(_send_pending(connection, Mock(send=send)))
        assert events == ["begin", "send", "rollback"]
    else:
        asyncio.run(_send_pending(connection, Mock(send=send)))
        assert events == ["begin", "send", "delete", "commit", "begin", "commit"]