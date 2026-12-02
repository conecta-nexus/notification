import asyncio
from collections.abc import Awaitable, Callable
import logging
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.policy import SMTP
from typing import Literal

from aiosmtplib import SMTP as AsyncSMTP
from aiosmtplib.errors import SMTPException, SMTPResponseException
import mailtrap as mt
from mailtrap.exceptions import APIError, AuthorizationError, ClientConfigurationError, MailtrapError
import requests

from src.core.config import Settings
from src.services.email_rendering import (
    RenderedEmail,
    TransactionalEmail,
    build_message,
    render_email,
)

logger = logging.getLogger(__name__)
FailureReason = Literal[
    "disabled", "configuration", "permanent", "temporary", "ambiguous"
]


class DeliveryError(Exception):
    def __init__(self, reason: FailureReason, attempts: int):
        self.reason = reason
        self.attempts = attempts
        super().__init__(f"SMTP delivery failed ({reason}).")


@dataclass(frozen=True)
class DeliveryReceipt:
    message_id: str
    attempts: int


class EmailDispatcher:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def send(self, context: TransactionalEmail) -> DeliveryReceipt:
        if not self.settings.email_transport_enabled:
            raise DeliveryError("disabled", 0)
        if self.settings.mailtrap_api_token:
            try:
                rendered = render_email(self.settings, context)
            except ValueError:
                raise DeliveryError("configuration", 0) from None
            return await self._send_with_retries(
                transport="Mailtrap",
                default_message_id=rendered.message_id,
                attempt_fn=lambda: self._attempt_mailtrap(rendered),
            )

        try:
            message = build_message(self.settings, context)
        except ValueError:
            raise DeliveryError("configuration", 0) from None
        return await self._send_with_retries(
            transport="SMTP",
            default_message_id=str(message["Message-ID"]),
            attempt_fn=lambda: self._attempt_smtp_result(message, context.recipient),
        )

    async def _send_with_retries(
        self,
        *,
        transport: str,
        default_message_id: str,
        attempt_fn: Callable[[], Awaitable[tuple[str | None, FailureReason | None]]],
    ) -> DeliveryReceipt:
        for attempt in range(1, 4):
            message_id, reason = await attempt_fn()
            if reason is None:
                return DeliveryReceipt(message_id or default_message_id, attempt)
            if reason != "temporary" or attempt == 3:
                logger.error(
                    "%s delivery failed reason=%s attempts=%d",
                    transport,
                    reason,
                    attempt,
                )
                raise DeliveryError(reason, attempt)
            await asyncio.sleep(
                self.settings.smtp_retry_base_delay * 2 ** (attempt - 1)
            )
        raise AssertionError("Email retry limit exceeded")

    async def _attempt_smtp_result(
        self, message: EmailMessage, recipient: str
    ) -> tuple[str | None, FailureReason | None]:
        return str(message["Message-ID"]), await self._attempt(message, recipient)

    async def _attempt_mailtrap(
        self, rendered: RenderedEmail
    ) -> tuple[str | None, FailureReason | None]:
        config = self.settings
        token = config.mailtrap_api_token.get_secret_value()
        mail = mt.Mail(
            sender=mt.Address(email=rendered.sender, name=rendered.sender_name),
            to=[mt.Address(email=rendered.recipient)],
            subject=rendered.subject,
            text=rendered.text,
            html=rendered.html,
            category=rendered.category,
        )

        def _deliver() -> dict:
            client = mt.MailtrapClient(
                token=token,
                sandbox=config.mailtrap_sandbox,
                sandbox_id=config.mailtrap_sandbox_id,
            )
            return client.send(mail)

        try:
            async with asyncio.timeout(config.smtp_timeout):
                response = await asyncio.to_thread(_deliver)
        except (AuthorizationError, ClientConfigurationError):
            return None, "permanent"
        except APIError as error:
            if error.status == 429 or error.status >= 500:
                return None, "temporary"
            return None, "permanent"
        except TimeoutError:
            return None, "ambiguous"
        except requests.Timeout:
            return None, "ambiguous"
        except (MailtrapError, requests.RequestException, OSError):
            return None, "temporary"

        if not response.get("success", False):
            return None, "permanent"
        message_ids = response.get("message_ids") or []
        first_id = str(message_ids[0]) if message_ids else rendered.message_id
        return first_id, None

    async def _attempt(
        self, message: EmailMessage, recipient: str
    ) -> FailureReason | None:
        config = self.settings
        client = AsyncSMTP(
            hostname=config.smtp_host,
            port=config.smtp_port,
            timeout=config.smtp_timeout,
            username=config.smtp_username.get_secret_value()
            if config.smtp_username
            else None,
            password=config.smtp_password.get_secret_value()
            if config.smtp_password
            else None,
            use_tls=config.smtp_tls_mode == "tls",
            start_tls=config.smtp_tls_mode == "starttls",
            validate_certs=True,
        )
        data_started = False
        try:
            async with asyncio.timeout(config.smtp_timeout):
                await client.connect()
                await client.mail(config.smtp_from_email)
                await client.rcpt(recipient)
                data_started = True
                await client.data(message.as_bytes(policy=SMTP))
        except SMTPResponseException as error:
            return "temporary" if 400 <= error.code < 500 else "permanent"
        except (OSError, TimeoutError, SMTPException) as error:
            if isinstance(error, ssl.SSLError) or isinstance(
                error.__cause__, ssl.SSLError
            ):
                return "permanent"
            if isinstance(error, (TimeoutError, OSError)):
                return "ambiguous" if data_started else "temporary"
            return "ambiguous" if data_started else "permanent"
        finally:
            client.close()
        return None
