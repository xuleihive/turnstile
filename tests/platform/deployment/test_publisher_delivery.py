from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID
from xml.etree import ElementTree

import httpx
import psycopg
import pytest

from backend.services.publisher_delivery import _send_pending, publisher_delivery
from turnstile_core.config import Settings
from turnstile_core.integrations.publisher_queue import PublisherQueue, PublisherWork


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