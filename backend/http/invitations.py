from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Response

from turnstile_core.domain.user_invitations import (
    InvitationSendResult,
    InvitationSendWrite,
    RegistrationCodeResult,
    RegistrationCodeWrite,
    RegistrationConfiguration,
    RegistrationResult,
    RegistrationWrite,
)
from turnstile_core.services.account_mail import AccountMailer
from turnstile_core.services.user_invitations import UserInvitationService

from .organization_management import Principal, Service
from .session import Config, require_allowed_write_origin

router = APIRouter(dependencies=[Depends(require_allowed_write_origin)])


def invitation_service(settings: Config, directory: Service) -> UserInvitationService:
    return UserInvitationService(directory, settings, AccountMailer(settings))


Invitations = Annotated[UserInvitationService, Depends(invitation_service)]


@router.get(
    "/api/v1/auth/registration/config",
    response_model=RegistrationConfiguration,
    tags=["Authentication"],
)
def registration_configuration(settings: Config, response: Response) -> RegistrationConfiguration:
    response.headers["Cache-Control"] = "no-store"
    return RegistrationConfiguration(available=settings.auth_invitations_enabled)


@router.post(
    "/api/v1/organization-management/invitations",
    response_model=list[InvitationSendResult],
    tags=["Organization management"],
)
def send_invitations(
    write: InvitationSendWrite, principal: Principal, service: Invitations, response: Response,
) -> list[InvitationSendResult]:
    response.headers["Cache-Control"] = "no-store"
    return service.send(principal, write)


@router.post(
    "/api/v1/auth/registration/code",
    response_model=RegistrationCodeResult,
    tags=["Authentication"],
)
def request_registration_code(
    write: RegistrationCodeWrite, service: Invitations, response: Response,
) -> RegistrationCodeResult:
    service.request_code(write)
    response.headers["Cache-Control"] = "no-store"
    return RegistrationCodeResult()


@router.post(
    "/api/v1/auth/registration",
    response_model=RegistrationResult,
    tags=["Authentication"],
)
def register(
    write: RegistrationWrite, service: Invitations, response: Response,
) -> RegistrationResult:
    service.register(write)
    response.headers["Cache-Control"] = "no-store"
    return RegistrationResult()
