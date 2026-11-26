from __future__ import annotations

import base64
import re
from email.utils import formatdate
from typing import Literal
from uuid import UUID
from xml.etree import ElementTree

import httpx
from pydantic import BaseModel, ConfigDict

from .reconciliation import ManagedIdentityTokenProvider

PUBLISHER_QUEUE = "publisher-work"


class PublisherWork(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[
        "publication", "availability", "availability_target", "release",
        "native_gateway", "bootstrap",
        "directory_sync", "directory_projection", "user_gateway",
    ]
    work_id: UUID


class PublisherQueue:
    def __init__(self, origin: str, client: httpx.Client) -> None:
        if not re.fullmatch(r"https://[a-z0-9]{3,24}\.queue\.core\.windows\.net/?", origin):
            raise ValueError("Publisher queue must use its Azure Storage HTTPS service origin")
        self._messages = f"{origin.rstrip('/')}/{PUBLISHER_QUEUE}/messages"
        self._client = client
        self._tokens = ManagedIdentityTokenProvider(client)

    def send(self, event: PublisherWork, delay_seconds: int = 0) -> None:
        body = ElementTree.Element("QueueMessage")
        text = ElementTree.SubElement(body, "MessageText")
        text.text = base64.b64encode(event.model_dump_json().encode()).decode("ascii")
        response = self._client.post(
            self._messages,
            params={"visibilitytimeout": delay_seconds, "messagettl": -1},
            headers={"Authorization": f"Bearer {self._tokens.token('https://storage.azure.com/')}",
                     "x-ms-date": formatdate(usegmt=True),
                     "Content-Type": "application/xml", "x-ms-version": "2023-11-03"},
            content=ElementTree.tostring(body, encoding="utf-8"),
            follow_redirects=False,
        )
        response.raise_for_status()
        if response.status_code != 201:
            raise RuntimeError("Publisher queue did not accept the event")