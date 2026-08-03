"""Sending invitation e-mails.

The relay is server-side infrastructure, so it is configured with environment
variables (``VD_SMTP_*``) and never through the browser. Nothing here is
required: with no relay configured an administrator still gets the invitation
link back in the browser and can pass it on by hand.

Sending is deliberately synchronous — an invitation is a rare, deliberate act
and the administrator wants to know there and then whether the mail went out —
but it is fail-soft: a broken relay returns an error string instead of raising,
so the account invitation itself still stands.
"""

from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr
from typing import Optional


def _env_bool(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


SMTP_ENABLED = _env_bool("VD_SMTP_ENABLED")
SMTP_HOST = os.environ.get("VD_SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("VD_SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("VD_SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.environ.get("VD_SMTP_PASSWORD", "")
SMTP_TLS = _env_bool("VD_SMTP_TLS")  # implicit TLS (SMTPS, usually port 465)
SMTP_STARTTLS = _env_bool("VD_SMTP_STARTTLS", "true")  # upgrade a plain connection
SMTP_FROM = os.environ.get("VD_SMTP_FROM", "").strip() or SMTP_USERNAME
SMTP_FROM_NAME = os.environ.get("VD_SMTP_FROM_NAME", "VarroDetector").strip()
SMTP_TIMEOUT = int(os.environ.get("VD_SMTP_TIMEOUT_SECONDS", "20"))


def email_enabled() -> bool:
    """Whether the server can actually deliver a message."""
    return SMTP_ENABLED and bool(SMTP_HOST) and bool(SMTP_FROM)


def send_email(recipient: str, subject: str, body: str) -> Optional[str]:
    """Send one plain-text message. Returns None on success, else the error."""
    if not email_enabled():
        return "No SMTP relay is configured on this server."

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr((SMTP_FROM_NAME or "VarroDetector", SMTP_FROM))
    message["To"] = recipient
    message.set_content(body)

    try:
        if SMTP_TLS:
            server: smtplib.SMTP = smtplib.SMTP_SSL(
                SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT, context=ssl.create_default_context()
            )
        else:
            server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT)
        with server:
            if SMTP_STARTTLS and not SMTP_TLS:
                server.starttls(context=ssl.create_default_context())
            if SMTP_USERNAME:
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        # The caller reports this to the administrator, who can then hand the
        # invitation link over by another route.
        return f"{type(exc).__name__}: {exc}"
    return None


def send_invite(recipient: str, link: str, inviter: str, expires_at: str) -> Optional[str]:
    """Send an invitation to the VarroDetector interface."""
    body = (
        f"{inviter} has invited you to VarroDetector, a tool that counts Varroa\n"
        f"mites on sticky-sheet photographs.\n"
        f"\n"
        f"Open the link below to choose a username and a password:\n"
        f"\n"
        f"    {link}\n"
        f"\n"
        f"The link works once and expires on {expires_at}.\n"
        f"If you were not expecting this invitation you can ignore this message.\n"
    )
    return send_email(recipient, "Your VarroDetector invitation", body)
