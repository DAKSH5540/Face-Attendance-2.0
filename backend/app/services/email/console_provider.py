from app.services.email.base import (
    EmailMessage,
    EmailProvider,
    EmailProviderUnavailableError,
)


class ConsoleEmailProvider(EmailProvider):
    """Development-only email provider that prints messages to stdout."""

    def __init__(self, environment: str) -> None:
        if environment not in ("development", "test"):
            raise EmailProviderUnavailableError(
                "Console email provider is strictly disabled outside development/test."
            )
        self.environment = environment

    def send(self, message: EmailMessage) -> None:
        print(
            "\n"
            "=== [DEV-ONLY CONSOLE EMAIL — NOT FOR PRODUCTION] ===\n"
            f"To: {message.to_email}\n"
            f"Subject: {message.subject}\n"
            f"{message.body_text}\n"
            "===================================================\n"
        )
