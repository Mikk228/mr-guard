"""Отправка уведомлений MR Guard через SMTP."""

import os
import smtplib
import ssl
import sys
from datetime import UTC, datetime, timedelta
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage


def _notifications_enabled() -> bool:
    """Отправка разрешена только при явно заданном значении 1."""
    return os.getenv("MR_GUARD_NOTIFY_ENABLED") == "1"


def _address(value):
    """Принимаем только один адрес без имени и дополнительных получателей."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        address = Address(addr_spec=value.strip())
        if address.username and address.domain:
            return address.addr_spec
    except (ValueError, IndexError, HeaderParseError):
        return None
    return None


def send_email(subject: str, body: str, to: str | None = None) -> None:
    """Если адрес автора недоступен, используем адрес из окружения."""
    if not _notifications_enabled():
        return

    recipient = _address(to) or _address(os.getenv("MR_GUARD_NOTIFY_EMAIL"))
    if not recipient:
        raise ValueError("Не задан корректный адрес получателя")

    sender = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)

    with smtplib.SMTP_SSL(
        os.getenv("SMTP_HOST", "smtp.gmail.com"),
        int(os.getenv("SMTP_PORT", "465")),
        context=ssl.create_default_context(),
        timeout=30,
    ) as server:
        server.login(sender, password)
        server.send_message(message)


def find_old_blockers(results, max_days=7):
    blockers = set()
    for result in results:
        for reason in result.get("reasons") or []:
            try:
                prefix = reason.split()[0]
                if prefix.startswith("!"):
                    blockers.add(int(prefix[1:]))
            except (AttributeError, IndexError, TypeError, ValueError):
                continue

    now = datetime.now(UTC)
    threshold = timedelta(days=max_days)
    old_blockers = []
    for mr in results:
        if mr.get("iid") not in blockers:
            continue
        try:
            created_at = datetime.fromisoformat(mr["created_at"])
            if now - created_at >= threshold:
                old_blockers.append(mr)
        except (KeyError, TypeError, ValueError):
            print(f"Пропущен MR !{mr['iid']}. Проверьте дату создания.", file=sys.stderr)
    return old_blockers


def notify_old_blockers(results, max_days=None):
    """Сбой уведомлений не должен прерывать аудит."""
    try:
        if not _notifications_enabled():
            return

        if max_days is None:
            max_days = int(os.getenv("MR_GUARD_MAX_DAYS", "7"))
        if max_days < 0:
            raise ValueError("Отрицательный порог")
        blockers = find_old_blockers(results, max_days)

        for mr in blockers:
            try:
                created_at = datetime.fromisoformat(mr["created_at"])
                days = (datetime.now(UTC) - created_at).days
                body = (
                    f"Merge Request !{mr['iid']} открыт уже {days} дн.\n"
                    "От него зависят другие открытые MR."
                )
                if mr.get("web_url"):
                    body += f"\n\nСсылка: {mr['web_url']}"
                send_email(
                    subject=f"MR Guard: MR !{mr['iid']} слишком долго открыт",
                    body=body,
                    to=mr.get("author_email"),
                )
            except Exception as exc:
                print(
                    f"Уведомление о MR !{mr['iid']} не отправлено. "
                    f"Проверьте настройки почты ({type(exc).__name__}).",
                    file=sys.stderr,
                )

    except Exception as exc:
        print(
            f"Уведомления не отправлены. Проверьте настройки "
            f"и данные MR ({type(exc).__name__}).",
            file=sys.stderr,
        )
