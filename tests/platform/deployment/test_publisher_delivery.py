from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from threading import Event
from typing import cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID
from xml.etree import ElementTree

import httpx
import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

from backend.services.publisher_delivery import (
    _relay,
    _send_pending,
    publisher_delivery,
    submit_model_availability,
)
from tests.backend.persistence.test_price_sync_concurrency import (
    pricing_postgres as pricing_postgres,
)
from turnstile_core.config import Settings
from turnstile_core.domain.model_availability import (
    ModelAvailabilityCommand,
    ModelAvailabilityConflict,
    ModelAvailabilityUnavailable,
)
from turnstile_core.integrations.publisher_queue import PublisherQueue, PublisherWork
from turnstile_core.persistence.pool_health import CONNECTION_HEALTH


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
        asyncio.run(_relay(database_url, Mock(), None, Mock()))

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
            connection: psycopg.AsyncConnection, queue: PublisherQueue, processor: Mock,
        ) -> None:
            await _send_pending(connection, queue, processor)
            drained.put_nowait(None)

        monkeypatch.setattr("backend.services.publisher_delivery._send_pending", observe_drain)
        async with await psycopg.AsyncConnection.connect(database_url, autocommit=True) as owner:
            await owner.execute("SELECT pg_advisory_lock(16249, 64019)")
            await owner.execute(
                "INSERT INTO publisher_work_delivery VALUES ('release', %s, now())", (subjects[0],),
            )
            queue, processor = Mock(send=send), Mock()
            relays = [asyncio.create_task(_relay(database_url, queue, None, processor))
                      for _ in subjects]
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
                processor.assert_not_called()
            finally:
                for relay in relays:
                    relay.cancel()
                await asyncio.gather(*relays, return_exceptions=True)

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
@pytest.mark.parametrize("processing_fails", [False, True])
def test_publisher_delivery_only_removes_event_after_queue_acknowledges(
    delivery_fails: bool, processing_fails: bool, kind: str, delay: int,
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
    def process(model_id: UUID) -> None:
        assert model_id == subject and events[-1] == "commit"
        events.append("process")
        if processing_fails:
            raise RuntimeError("Direct execution unavailable; original queue is retained")

    if delivery_fails:
        with pytest.raises(httpx.ConnectError):
            asyncio.run(_send_pending(connection, Mock(send=send), process))
        assert events == ["begin", "send", "rollback"]
    elif processing_fails and kind == "availability" and delay == 0:
        with pytest.raises(RuntimeError, match="original queue is retained"):
            asyncio.run(_send_pending(connection, Mock(send=send), process))
        assert events == ["begin", "send", "delete", "commit", "process"]
    else:
        asyncio.run(_send_pending(connection, Mock(send=send), process))
        assert events == ["begin", "send", "delete", "commit",
                          *(["process"] if kind == "availability" and delay == 0 else []),
                          "begin", "commit"]