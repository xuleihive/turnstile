from __future__ import annotations

import re
from typing import Literal
from uuid import UUID

from pydantic import ConfigDict, Field, SecretStr, field_validator, model_validator

from .directory import DirectoryModel, normalized_email

AccountLocale = Literal["en", "zh-CN", "zh-TW", "ja", "ko"]


class InvitationSendWrite(DirectoryModel):
    person_ids: list[UUID] = Field(min_length=1, max_length=50)
    locale: AccountLocale = "en"

    @field_validator("person_ids")
    @classmethod
    def unique_people(cls, values: list[UUID]) -> list[UUID]:
        if len(set(values)) != len(values):
            raise ValueError("Select each person only once")
        return values


class InvitationSendResult(DirectoryModel):
    person_id: UUID
    email: str | None = None
    status: Literal["sent", "failed"]
    detail: str | None = None


class RegistrationProof(DirectoryModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)
    token: SecretStr
    email: str = Field(min_length=3, max_length=255)

    @field_validator("token")
    @classmethod
    def valid_token(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", value.get_secret_value()):
            raise ValueError("Invalid invitation")
        return value

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return normalized_email(value)


class RegistrationCodeWrite(RegistrationProof):
    locale: AccountLocale = "en"


class RegistrationWrite(RegistrationProof):
    code: SecretStr
    password: SecretStr
    confirm_password: SecretStr

    @field_validator("code")
    @classmethod
    def valid_code(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch(r"[0-9]{6}", value.get_secret_value()):
            raise ValueError("Enter the six-digit verification code")
        return value

    @field_validator("password")
    @classmethod
    def valid_password(cls, value: SecretStr) -> SecretStr:
        if not 12 <= len(value.get_secret_value()) <= 256:
            raise ValueError("Password must contain between 12 and 256 characters")
        return value

    @model_validator(mode="after")
    def matching_password(self) -> RegistrationWrite:
        if self.password.get_secret_value() != self.confirm_password.get_secret_value():
            raise ValueError("Passwords do not match")
        return self


class RegistrationConfiguration(DirectoryModel):
    available: bool
    minimum_password_length: int = 12
    maximum_password_length: int = 256
    code_length: int = 6
    code_validity_seconds: int = 600
    resend_seconds: int = 60


class RegistrationCodeResult(DirectoryModel):
    sent: Literal[True] = True


class RegistrationResult(DirectoryModel):
    registered: Literal[True] = True
