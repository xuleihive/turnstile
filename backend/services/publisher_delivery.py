from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager, suppress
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


def prepare_model_availability(settings: Settings, model_id: UUID) -> None:
    origin, key = settings.publisher_api_origin, settings.publisher_availability_key
    if (origin is None or key is None
            or not re.fullmatch(r"https://[a-z0-9-]+\.azurewebsites\.net/?", origin)):
        raise ModelAvailabilityUnavailable("Publisher availability endpoint is not configured")
    try:
        with httpx.Client(timeout=180, follow_redirects=False, trust_env=False) as client:
            response = client.post(
                f"{origin.rstrip('/')}/api/model-availability/{model_id}/prepare",
                headers={"x-functions-key": key.get_secret_value()},
            )
    except httpx.HTTPError:
        raise ModelAvailabilityUnavailable("Publisher availability verification failed") from None
    if response.status_code != 204:
        raise ModelAvailabilityUnavailable("Publisher availability verification failed")


async def _send_pending(
    connection: psycopg.AsyncConnection, queue: PublisherQueue,
) -> None:
    while True:
        async with connection.transaction():
            cursor = await connection.execute(
                """SELECT kind, work_id,
                          GREATEST(0, ceil(EXTRACT(EPOCH FROM
                              available_at - clock_timestamp())))::int
                   FROM publisher_work_delivery
                         WHERE kind NOT IN ('native_gateway', 'bootstrap', 'directory_sync',
                                                  'directory_projection', 'user_gateway')
                      OR available_at <= clock_timestamp()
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


async def _send_due_availability_rechecks(
    connection: psycopg.AsyncConnection, queue: PublisherQueue,
) -> None:
    while True:
        async with connection.transaction():
            cursor = await connection.execute(
                """SELECT target_id FROM model_availability_target_recovery
                   WHERE available_at <= clock_timestamp()
                   ORDER BY available_at, target_id LIMIT 1 FOR UPDATE""",
            )
            target = await cursor.fetchone()
            if target is None:
                return
            target_id, = target
            await asyncio.to_thread(queue.send, PublisherWork(
                kind="availability_target", work_id=target_id,
            ))
            await connection.execute(
                """UPDATE model_availability_target_recovery
                   SET dispatched = TRUE, available_at = clock_timestamp() + interval '5 minutes'
                   WHERE target_id = %s""",
                (target_id,),
            )


async def _relay(
    database_url: str, queue: PublisherQueue, bootstrap_target: UUID | None,
    directory_workers: tuple[bool, bool, bool] = (False, False, False),
) -> None:
    while True:
        try:
            async with await psycopg.AsyncConnection.connect(
                make_conninfo(database_url, **CONNECTION_HEALTH),
                autocommit=True, row_factory=tuple_row,
            ) as connection:
                await connection.execute("LISTEN turnstile_publisher_work")
                await connection.execute(
                    "SELECT configure_directory_publisher_work(%s,%s,%s)", directory_workers,
                )
                if bootstrap_target is not None:
                    installed = await connection.execute(
                        "SELECT 1 FROM gateway_publication WHERE id = %s",
                        (uuid5(bootstrap_target, "fixed-program-installation"),),
                    )
                    if await installed.fetchone() is None:
                        await connection.execute(
                            """INSERT INTO publisher_work_delivery (kind, work_id, available_at)
                               VALUES ('bootstrap', %s, now())
                               ON CONFLICT (kind, work_id) DO NOTHING""",
                            (bootstrap_target,),
                        )
                while True:
                    await _send_pending(connection, queue)
                    await _send_due_availability_rechecks(connection, queue)
                    due = await connection.execute(
                        """SELECT GREATEST(0, EXTRACT(EPOCH FROM
                                   min(available_at) - clock_timestamp()))::float
                           FROM (
                               SELECT available_at FROM publisher_work_delivery
                               WHERE kind IN ('native_gateway', 'bootstrap', 'directory_sync',
                                              'directory_projection', 'user_gateway')
                               UNION ALL SELECT available_at FROM model_availability_target_recovery
                           ) scheduled
                           HAVING count(*) > 0""",
                    )
                    pending = await due.fetchone()
                    # Keep one keyed recheck in PostgreSQL until it is due. A live
                    # binding event can bring it forward without leaving a delayed copy.
                    async with aclosing(connection.notifies(
                        stop_after=1, timeout=pending[0] if pending is not None else None,
                    )) as notifications:
                        async for _ in notifications:
                            break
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
            _relay(settings.database_url, queue, settings.publisher_bootstrap_target_id, (
                settings.directory_sync_enabled, settings.directory_identity_projection_enabled,
                settings.client_gateway_enabled,
            )),
        )
        try:
            yield
        finally:
            relay.cancel()
            with suppress(asyncio.CancelledError):
                await relay