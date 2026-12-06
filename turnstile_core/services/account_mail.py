"""SMTP account emails. Invitation credentials stay in the URL fragment, not access logs."""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from html import escape
from urllib.parse import urlencode

from ..config import Settings
from ..domain.directory import DirectoryError, normalized_email
from ..domain.user_invitations import AccountLocale

logger = logging.getLogger(__name__)

_COPY: dict[AccountLocale, tuple[str, str, str, str, str]] = {
    "en": (
        "Your Turnstile invitation",
        "Your administrator has invited you to Turnstile. Open the registration page, "
        "verify this email address, and choose your password. Your existing department "
        "and access permissions will be retained.",
        "Register your account",
        "Your Turnstile registration code",
        "Enter this code on the registration page. It expires in 10 minutes. "
        "Never share your password or verification code.",
    ),
    "zh-CN": (
        "Turnstile 注册邀请",
        "管理员已邀请你使用 Turnstile。请打开注册页面，验证本邮件的收件邮箱并设置密码。"
        "注册后将沿用你已有的部门和访问权限。",
        "注册账号",
        "Turnstile 注册验证码",
        "请在注册页面输入此验证码，10 分钟内有效。请勿向任何人分享密码或验证码。",
    ),
    "zh-TW": (
        "Turnstile 註冊邀請",
        "管理員已邀請你使用 Turnstile。請開啟註冊頁面，驗證本郵件的收件信箱並設定密碼。"
        "註冊後將沿用你現有的部門與存取權限。",
        "註冊帳號",
        "Turnstile 註冊驗證碼",
        "請在註冊頁面輸入此驗證碼，10 分鐘內有效。請勿向任何人分享密碼或驗證碼。",
    ),
    "ja": (
        "Turnstile へのご招待",
        "管理者から Turnstile に招待されました。登録ページでこのメールアドレスを確認し、"
        "パスワードを設定してください。既存の所属部門とアクセス権限は維持されます。",
        "アカウントを登録",
        "Turnstile 登録確認コード",
        "登録ページにこのコードを入力してください。有効期限は10分です。"
        "パスワードや確認コードを他の人に共有しないでください。",
    ),
    "ko": (
        "Turnstile 가입 초대",
        "관리자가 Turnstile에 초대했습니다. 가입 페이지에서 이 이메일 주소를 인증하고 "
        "비밀번호를 설정하세요. 기존 부서와 접근 권한이 유지됩니다.",
        "계정 등록",
        "Turnstile 가입 인증 코드",
        "가입 페이지에 이 코드를 입력하세요. 10분 동안 유효합니다. "
        "비밀번호나 인증 코드를 다른 사람과 공유하지 마세요.",
    ),
}


class AccountMailer:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def send_invitation(self, email: str, token: str, locale: AccountLocale) -> None:
        title, description, button, _, _ = _COPY[locale]
        link = f"{self.settings.auth_invitation_url}#{urlencode({'invitation': token})}"
        self._send(
            email, title, f"{description}\n\n{button}: {link}",
            f"<p>{escape(description)}</p>"
            f'<p><a href="{escape(link, quote=True)}">{escape(button)}</a></p>',
        )

    def send_code(self, email: str, code: str, locale: AccountLocale) -> None:
        _, _, _, title, description = _COPY[locale]
        self._send(
            email, title, f"{code}\n\n{description}",
            f'<p style="font-size:28px;letter-spacing:6px"><strong>{escape(code)}</strong></p>'
            f"<p>{escape(description)}</p>",
        )

    def _send(self, email: str, subject: str, text: str, body: str) -> None:
        if not self.settings.auth_invitations_enabled:
            raise DirectoryError("invitations_unavailable", "注册邀请尚未启用。", 503)
        message = EmailMessage()
        message["From"] = self.settings.smtp_sender
        message["To"] = normalized_email(email)
        message["Subject"] = subject
        message.set_content(text)
        message.add_alternative(
            '<!doctype html><html><body style="font-family:Arial,sans-serif;'
            'color:#17212b;line-height:1.7;padding:24px">'
            f"<h2>Turnstile</h2>{body}</body></html>",
            subtype="html",
        )
        try:
            client = (
                smtplib.SMTP_SSL(
                    self.settings.smtp_host, self.settings.smtp_port, timeout=10,
                    context=ssl.create_default_context(),
                )
                if self.settings.smtp_security == "ssl"
                else smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=10)
            )
            with client:
                if self.settings.smtp_security == "starttls":
                    client.starttls(context=ssl.create_default_context())
                if self.settings.smtp_username:
                    assert self.settings.smtp_password is not None
                    client.login(
                        self.settings.smtp_username,
                        self.settings.smtp_password.get_secret_value(),
                    )
                refused = client.send_message(message)
                if refused:
                    raise smtplib.SMTPRecipientsRefused(refused)
        except (smtplib.SMTPException, OSError) as error:
            logger.warning("Account email send could not be confirmed: %s", type(error).__name__)
            raise DirectoryError(
                "invitation_email_failed", "邮件发送未能确认，请稍后重试。", 503,
            ) from error
