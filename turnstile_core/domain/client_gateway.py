from __future__ import annotations

from typing import Literal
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


def gateway_token_audience(gateway_profile_id: UUID) -> str:
    return f"urn:turnstile:gateway:{gateway_profile_id}"