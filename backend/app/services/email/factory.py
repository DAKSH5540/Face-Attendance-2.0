from app.core import config
from app.services.email.base import (
    EmailMessage,
    EmailProvider,
    EmailProviderUnavailableError,
)
from app.services.email.console_provider import ConsoleEmailProvider
from app.services.email.smtp_provider import SMTPEmailProvider


class DisabledEmailProvider(EmailProvider):
    """Fallback provider when email delivery is unconfigured."""

    def send(self, message: EmailMessage) -> None:
        raise EmailProviderUnavailableError(
            "Email delivery provider is not configured (EMAIL_PROVIDER=disabled)."
        )


def get_email_provider() -> EmailProvider:
    """Instantiate the configured email provider with environment safety checks."""
    provider = config.EMAIL_PROVIDER
    env = config.ENVIRONMENT

    if provider == "console":
        return ConsoleEmailProvider(environment=env)

    if provider == "smtp":
        return SMTPEmailProvider(
            host=config.SMTP_HOST,
            port=config.SMTP_PORT,
            username=config.SMTP_USERNAME,
            password=config.SMTP_PASSWORD,
            from_email=config.SMTP_FROM_EMAIL,
            use_tls=config.SMTP_USE_TLS,
        )

    return DisabledEmailProvider()
