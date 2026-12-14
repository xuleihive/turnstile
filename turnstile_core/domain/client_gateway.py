from __future__ import annotations

import hashlib
import re
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import AwareDatetime, Field

from .models import StrictModel

ClientGatewayAccessKind = Literal["application_owner", "platform_default", "owner"]


class GatewayUserIdentity(StrictModel):
    user_id: UUID
    person_id: str = Field(min_length=1, max_length=255)
    user_name: str = Field(min_length=1, max_length=255)
    grant_id: UUID
    installation_id: UUID
    gateway_profile_id: UUID
    application_id: UUID
    subscription_id: UUID
    apim_subscription_id: str = Field(pattern=r"^turnstile-user-[a-f0-9]{32}$")
    organization_id: str = Field(min_length=1, max_length=255)
    organization_name: str = Field(min_length=1, max_length=255)
    department_id: str = Field(min_length=1, max_length=255)
    department_name: str = Field(min_length=1, max_length=255)
    role: Literal["owner", "member"]
    permission_revision: int = Field(ge=0, le=2**63 - 1, strict=True)
    user_revision: int = Field(ge=1, le=2**63 - 1, strict=True)
    grant_revision: int = Field(ge=1, le=2**63 - 1, strict=True)


class GatewayUserGrantState(StrictModel):
    version: Literal[1] = 1
    identity: GatewayUserIdentity
    active: bool = Field(strict=True)
    expires_at: AwareDatetime
    image_revision: int = Field(default=0, ge=0, le=2**63 - 1, strict=True)
    image_expires_at: AwareDatetime | None = None
    role_allowed_models: tuple[str, ...] = ()
    router_allowed_models: tuple[str, ...] = Field(
        default=(), exclude_if=lambda value: not value,
    )


def gateway_token_audience(
    gateway_profile_id: UUID, *, jwt_only: bool = False, gateway_url: str | None = None,
) -> str:
    audience = f"urn:turnstile:gateway:{gateway_profile_id}"
    if not jwt_only:
        return audience
    if gateway_url is None:
        raise ValueError("JWT-only tokens require a prepared gateway endpoint")
    return audience + ":user:v2:" + hashlib.sha256(gateway_url.encode()).hexdigest()


def jwt_only_gateway_url(source: str, fingerprint: str | None = None) -> str:
    address = urlsplit(source)
    if (address.scheme != "https" or not address.hostname or address.username or address.password
        or address.query or address.fragment or not address.path.strip("/")
        or source.endswith("/") or "%" in address.path or ";" in address.path):
        raise ValueError("JWT-only access requires the verified HTTPS API endpoint")
    if fingerprint is not None and re.fullmatch(r"[a-f0-9]{24}", fingerprint) is None:
        raise ValueError("JWT-only ingress fingerprint is invalid")
    return source + "-users" + ("-" + fingerprint if fingerprint is not None else "")


def is_jwt_only_gateway_url(source: str, candidate: object) -> bool:
    return isinstance(candidate, str) and re.fullmatch(
        re.escape(jwt_only_gateway_url(source)) + r"-[a-f0-9]{24}", candidate,
    ) is not None