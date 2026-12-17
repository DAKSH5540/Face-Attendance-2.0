import smtplib
from email.message import EmailMessage as StdEmailMessage
from typing import Optional

from app.services.email.base import (
    EmailDeliveryError,
    EmailMessage,
    EmailProvider,
    EmailProviderUnavailableError,
)


class SMTPEmailProvider(EmailProvider):
    """Environment-configured SMTP email delivery provider."""

    def __init__(
        self,
        host: Optional[str],
        port: int,
        username: Optional[str],
        password: Optional[str],
        from_email: Optional[str],
        use_tls: bool = True,
    ) -> None:
        if not host or not host.strip():
            raise EmailProviderUnavailableError("SMTP_HOST is not configured.")
        if not from_email or not from_email.strip():
            raise EmailProviderUnavailableError("SMTP_FROM_EMAIL is not configured.")
        if (username and not password) or (password and not username):
            raise EmailProviderUnavailableError(
                "Both SMTP_USERNAME and SMTP_PASSWORD must be configured together."
            )
        self.host = host.strip()
        self.port = port
        self.username = username
        self.password = password
        self.from_email = from_email.strip()
        self.use_tls = use_tls

    def send(self, message: EmailMessage) -> None:
        mime_msg = StdEmailMessage()
        mime_msg["From"] = self.from_email
        mime_msg["To"] = message.to_email
        mime_msg["Subject"] = message.subject
        mime_msg.set_content(message.body_text)
        if message.body_html:
            mime_msg.add_alternative(message.body_html, subtype="html")

        try:
            with smtplib.SMTP(self.host, self.port, timeout=15) as server:
                if self.use_tls:
                    server.starttls()
                if self.username and self.password:
                    server.login(self.username, self.password)
                server.send_message(mime_msg)
        except (smtplib.SMTPException, OSError) as exc:
            raise EmailDeliveryError(
                f"SMTP delivery failed: {type(exc).__name__}"
            ) from exc
