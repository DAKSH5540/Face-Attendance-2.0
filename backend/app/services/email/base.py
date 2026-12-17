from abc import ABC, abstractmethod
from dataclasses import dataclass


class EmailDeliveryError(Exception):
    """Raised when email delivery fails."""


class EmailProviderUnavailableError(EmailDeliveryError):
    """Raised when no email provider is configured or allowed in the current environment."""


@dataclass(frozen=True)
class EmailMessage:
    to_email: str
    subject: str
    body_text: str
    body_html: str = ""


class EmailProvider(ABC):
    """Abstract email delivery provider."""

    @abstractmethod
    def send(self, message: EmailMessage) -> None:
        """Deliver an email message or raise EmailDeliveryError."""
