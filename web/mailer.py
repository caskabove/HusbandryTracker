"""Sending email through the install's own mail account (see CONTEXT.md: Status Report; ADR 0066;
RHA-135): plain SMTP with a username and an app password, stdlib only.

Outlook.com, Hotmail, MSN and Live accounts no longer accept a password for sending mail at all
(Microsoft requires its own sign-in, OAuth, since September 2024), so they're not offered as a
preset and the Admin page says to use another account. Microsoft sign-in is later work.
"""
from __future__ import annotations

import re
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

SEND_TIMEOUT_SECONDS = 20
SECURITY_CHOICES = ("starttls", "ssl", "none")

# Providers that still take an app password. host, port, security, and a hint for the Admin page.
PRESETS: dict[str, dict] = {
    "gmail": {"label": "Gmail", "host": "smtp.gmail.com", "port": 587, "security": "starttls",
              "hint": "Needs 2-Step Verification on, then an app password from your Google Account "
                      "(Security, App passwords)."},
    "icloud": {"label": "iCloud Mail", "host": "smtp.mail.me.com", "port": 587, "security": "starttls",
               "hint": "Use an app-specific password from your Apple Account (Sign-In and Security)."},
    "yahoo": {"label": "Yahoo Mail", "host": "smtp.mail.yahoo.com", "port": 465, "security": "ssl",
              "hint": "Generate an app password in Yahoo Account Security."},
    "fastmail": {"label": "Fastmail", "host": "smtp.fastmail.com", "port": 465, "security": "ssl",
                 "hint": "Create an app password in Settings, Privacy & Security."},
    "zoho": {"label": "Zoho Mail", "host": "smtp.zoho.com", "port": 465, "security": "ssl",
             "hint": "With two-factor sign-in on, use an application-specific password."},
}
OUTLOOK_DOMAINS = ("outlook.", "hotmail.", "live.", "msn.")
OUTLOOK_NOTE = ("Outlook.com, Hotmail, MSN and Live accounts can't send this way any more: Microsoft "
                "only allows its own sign-in for them. Use a different account (Gmail, iCloud, Yahoo, "
                "Fastmail or your own domain's mail) to send Status Reports.")

_EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


class MailError(Exception):
    """A send that failed, with a message fit for the Account or Admin page."""


@dataclass(frozen=True)
class MailAccount:
    host: str
    port: int
    security: str
    username: str
    password: str
    sender: str


def is_email(value: str) -> bool:
    return bool(_EMAIL.match(value.strip()))


def parse_recipients(text: str | None) -> list[str]:
    """Addresses one per line (commas and semicolons work too). Raises ValueError on a bad one."""
    addresses: list[str] = []
    for part in re.split(r"[\s,;]+", text or ""):
        if not part:
            continue
        if not is_email(part):
            raise ValueError(f"\"{part}\" isn't an email address.")
        if part.lower() not in (a.lower() for a in addresses):
            addresses.append(part)
    return addresses


def is_outlook_family(address_or_host: str | None) -> bool:
    value = (address_or_host or "").lower()
    domain = value.split("@", 1)[1] if "@" in value else value
    return domain.startswith(OUTLOOK_DOMAINS) or "office365" in domain or domain.endswith("outlook.com")


def account_from_settings(settings: dict) -> MailAccount | None:
    """The configured account, or None if the Admin hasn't finished setting one up."""
    if not settings.get("smtp_host") or not settings.get("smtp_username") or not settings.get("smtp_password"):
        return None
    return MailAccount(host=settings["smtp_host"], port=int(settings.get("smtp_port") or 587),
                       security=settings.get("smtp_security") or "starttls",
                       username=settings["smtp_username"], password=settings["smtp_password"],
                       sender=settings.get("smtp_from") or settings["smtp_username"])


def build_message(account: MailAccount, recipients: list[str], subject: str, text: str,
                  html: str | None = None) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr(("Husbandry Tracker", account.sender))
    message["To"] = ", ".join(recipients)
    domain = account.sender.split("@", 1)[-1] or "husbandrytracker.local"
    message["Message-ID"] = make_msgid(domain=domain)
    message.set_content(text)
    if html:
        message.add_alternative(html, subtype="html")
    return message


def send(account: MailAccount, recipients: list[str], subject: str, text: str, html: str | None = None) -> None:
    """Sends one message. Raises MailError with a readable reason on any failure."""
    if not recipients:
        raise MailError("There's no one to send it to.")
    message = build_message(account, recipients, subject, text, html)
    context = ssl.create_default_context()
    try:
        if account.security == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(account.host, account.port, timeout=SEND_TIMEOUT_SECONDS,
                                                    context=context)
        else:
            server = smtplib.SMTP(account.host, account.port, timeout=SEND_TIMEOUT_SECONDS)
        with server:
            if account.security == "starttls":
                server.starttls(context=context)
            server.login(account.username, account.password)
            server.send_message(message)
    except smtplib.SMTPAuthenticationError as exc:
        hint = f" {OUTLOOK_NOTE}" if is_outlook_family(account.username) or is_outlook_family(account.host) else \
            " Check the username and that the password is an app password, not your normal one."
        raise MailError(f"The mail server refused the sign-in ({exc.smtp_code}).{hint}") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise MailError(f"The mail server refused the address(es): {', '.join(exc.recipients)}.") from exc
    except smtplib.SMTPException as exc:
        raise MailError(f"The mail server said: {exc}") from exc
    except (OSError, ssl.SSLError) as exc:
        raise MailError(f"Couldn't reach {account.host}:{account.port} ({exc}).") from exc
