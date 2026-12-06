from __future__ import annotations

import secrets
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

import pytest
from pydantic import ValidationError

from turnstile_core.config import Settings
from turnstile_core.domain.directory import DirectoryError
from turnstile_core.services.account_mail import AccountMailer


def mail_settings(**changes: Any) -> Settings:
    values = {
        "_env_file": None,
        "database_url": "postgresql://test",
        "directory_source": "database",
        "organization_management_enabled": True,
        "auth_invitations_enabled": True,
        "auth_invitation_url": "https://turnstile.example.test/register",
        "auth_email_code_secret": secrets.token_hex(32),
        "smtp_host": "localhost",
        "smtp_sender": "invite@example.test",
        **changes,
    }
    return Settings(**values)


class SmtpCapture:
    def __init__(self) -> None:
        self.messages: list[EmailMessage] = []
        self.tls = False
        self.credentials: tuple[str, str] | None = None
        self.refused: dict[str, tuple[int, bytes]] = {}

    def __enter__(self) -> SmtpCapture:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def starttls(self, *, context: ssl.SSLContext) -> None:
        self.tls = context.verify_mode == ssl.CERT_REQUIRED

    def login(self, user: str, password: str) -> None:
        self.credentials = user, password

    def send_message(self, message: EmailMessage) -> dict[str, tuple[int, bytes]]:
        self.messages.append(message)
        return self.refused


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> SmtpCapture:
    capture = SmtpCapture()
    monkeypatch.setattr(smtplib, "SMTP", lambda *args, **kwargs: capture)
    return capture


def test_invitation_and_code_use_instance_link_and_distinct_emails(smtp: SmtpCapture) -> None:
    mailer = AccountMailer(mail_settings())
    token = secrets.token_urlsafe(32)
    mailer.send_invitation("Employee@Example.test", token, "zh-CN")
    mailer.send_code("employee@example.test", "123456", "zh-CN")
    invitation, code = smtp.messages
    invitation_body = invitation.get_body(preferencelist=("plain",))
    code_body = code.get_body(preferencelist=("plain",))
    assert invitation_body is not None and code_body is not None
    assert invitation["To"] == "employee@example.test"
    assert f"https://turnstile.example.test/register#invitation={token}" in str(
        invitation_body.get_content()
    )
    assert "123456" not in invitation.as_string()
    assert "123456" in str(code_body.get_content())
    assert token not in code.as_string()
    assert smtp.tls


def test_smtp_refusal_is_explicit_and_logs_no_credentials(
    smtp: SmtpCapture, caplog: pytest.LogCaptureFixture,
) -> None:
    smtp.refused = {"employee@example.test": (550, b"Refused")}
    password = secrets.token_urlsafe(24)
    mailer = AccountMailer(mail_settings(smtp_username="test-account", smtp_password=password))
    with pytest.raises(DirectoryError, match="邮件发送未能确认") as failure:
        mailer.send_code("employee@example.test", "654321", "en")
    assert failure.value.status == 503
    assert smtp.credentials == ("test-account", password)
    assert password not in caplog.text
    assert "654321" not in caplog.text
    assert "employee@example.test" not in caplog.text


@pytest.mark.parametrize("changes", [
    {"auth_email_code_secret": None},
    {"auth_invitation_url": "http://turnstile.example.test/register"},
    {"auth_invitation_url": "https://turnstile.example.test/register?invitation=secret"},
    {"smtp_security": "none", "smtp_host": "mail.example.test"},
    {"smtp_username": "test-account"},
])
def test_incomplete_or_insecure_enabled_mail_configuration_is_rejected(
    changes: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        mail_settings(**changes)
