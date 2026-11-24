from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from functools import partial
from uuid import UUID, uuid5

import httpx
import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import tuple_row

from turnstile_core.config import Settings
from turnstile_core.domain.model_availability import (
    ModelAvailabilityCommand,
    ModelAvailabilityConflict,
    ModelAvailabilityOperation,
    ModelAvailabilityUnavailable,
)
from turnstile_core.integrations.publisher_queue import PublisherQueue, PublisherWork
from turnstile_core.persistence.pool_health import CONNECTION_HEALTH

logger = logging.getLogger(__name__)


def submit_model_availability(
    settings: Settings, model_id: UUID, command: ModelAvailabilityCommand, actor: str,
) -> ModelAvailabilityOperation:
    origin, key = settings.publisher_api_origin, settings.publisher_availability_key
    if (origin is None or key is None
            or not re.fullmatch(r"https://[a-z0-9-]+\.azurewebsites\.net/?", origin)):
        raise ModelAvailabilityUnavailable("Publisher availability endpoint is not configured")
    try:
        with httpx.Client(timeout=180, follow_redirects=False, trust_env=False) as client:
            response = client.post(
                f"{origin.rstrip('/')}/api/model-availability/{model_id}/prepare?submit=true",
                headers={"x-functions-key": key.get_secret_value()},
                json={"command": command.model_dump(mode="json"), "actor": actor},
            )
    except httpx.HTTPError:
        raise ModelAvailabilityUnavailable("Publisher availability submission failed") from None
    if response.status_code == 404:
        raise LookupError("Model availability identity is unknown")
    if response.status_code == 409:
        raise ModelAvailabilityConflict("Model availability revision changed")
    if response.status_code != 202:
        raise ModelAvailabilityUnavailable("Publisher availability submission failed")
    try:
        operation = ModelAvailabilityOperation.model_validate(response.json())
    except (ValueError, TypeError):
        raise ModelAvailabilityUnavailable("Publisher availability operation is invalid") from None
    if (operation.model_id != model_id or operation.idempotency_key != command.idempotency_key
            or operation.expected_revision != command.expected_revision
            or operation.desired_enabled != command.enabled or operation.created_by != actor):
        raise ModelAvailabilityUnavailable("Publisher availability operation identity changed")
    return operation


def prepare_model_availability(
    settings: Settings, model_id: UUID, *, process: bool = False,
) -> None:
    origin, key = settings.publisher_api_origin, settings.publisher_availability_key
    if (origin is None or key is None
            or not re.fullmatch(r"https://[a-z0-9-]+\.azurewebsites\.net/?", origin)):
        raise ModelAvailabilityUnavailable("Publisher availability endpoint is not configured")
    try:
        with httpx.Client(timeout=180, follow_redirects=False, trust_env=False) as client:
            response = client.post(
                f"{origin.rstrip('/')}/api/model-availability/{model_id}/prepare"
                + ("?process=true" if process else ""),
                headers={"x-functions-key": key.get_secret_value()},
            )
    except httpx.HTTPError:
        raise ModelAvailabilityUnavailable("Publisher availability verification failed") from None
    if response.status_code != 204:
        raise ModelAvailabilityUnavailable("Publisher availability verification failed")


async def _send_pending(
    connection: psycopg.AsyncConnection, queue: PublisherQueue,
    availability_processor: Callable[[UUID], None] | None = None,
) -> None:
    while True:
        async with connection.transaction():
            cursor = await connection.execute(
                """SELECT kind, work_id,
                          GREATEST(0, ceil(EXTRACT(EPOCH FROM
                              available_at - clock_timestamp())))::int
                   FROM publisher_work_delivery
                   ORDER BY available_at, kind, work_id LIMIT 1 FOR UPDATE""",
            )
            record = await cursor.fetchone()
            if record is None:
                return
            kind, work_id, delay = record
            event = PublisherWork(kind=kind, work_id=work_id)
            await asyncio.to_thread(queue.send, event, delay)
            await connection.execute(
                "DELETE FROM publisher_work_delivery WHERE kind = %s AND work_id = %s",
                (kind, work_id),
            )
        if kind == "availability" and delay == 0 and availability_processor is not None:
            await asyncio.to_thread(availability_processor, work_id)


async def _relay(
    database_url: str, queue: PublisherQueue, bootstrap_target: UUID | None,
    availability_processor: Callable[[UUID], None],
) -> None:
    while True:
        try:
            async with await psycopg.AsyncConnection.connect(
                make_conninfo(database_url, **CONNECTION_HEALTH),
                autocommit=True, row_factory=tuple_row,
            ) as connection:
                await connection.execute("SELECT pg_advisory_lock(16249, 64019)")
                await connection.execute("LISTEN turnstile_publisher_work")
                if bootstrap_target is not None:
                    installed = await connection.execute(
                        "SELECT 1 FROM gateway_publication WHERE id = %s",
                        (uuid5(bootstrap_target, "fixed-program-installation"),),
                    )
                    if await installed.fetchone() is None:
                        event = PublisherWork(kind="bootstrap", work_id=bootstrap_target)
                        await asyncio.to_thread(queue.send, event)
                while True:
                    await _send_pending(connection, queue, availability_processor)
                    async with aclosing(connection.notifies(stop_after=1)) as notifications:
                        await anext(notifications)
        except (psycopg.Error, httpx.HTTPError, RuntimeError) as error:
            logger.warning("Publisher work delivery interrupted: %s", type(error).__name__)
            await asyncio.sleep(5)


@asynccontextmanager
async def publisher_delivery(settings: Settings) -> AsyncIterator[None]:
    origin = settings.publisher_queue_origin
    if not (origin or settings.publisher_api_origin or settings.publisher_availability_key):
        yield
        return
    if not origin or not settings.database_url or not settings.publisher_api_origin or (
        not settings.publisher_availability_key
    ):
        raise RuntimeError("Publisher delivery requires the database, queue, and endpoint")
    with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
        queue = PublisherQueue(origin, client)
        relay = asyncio.create_task(
            _relay(settings.database_url, queue, settings.publisher_bootstrap_target_id,
                   partial(prepare_model_availability, settings, process=True)),
        )
        try:
            yield
        finally:
            relay.cancel()
            with suppress(asyncio.CancelledError):
                await relay