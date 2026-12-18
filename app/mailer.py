"""Outbound email for approved recovery drafts.

There is exactly one real sending channel: SMTP, configured by the
operator through environment variables (SMTP_HOST, SMTP_PORT,
SMTP_USER, SMTP_PASS, SMTP_FROM). When SMTP is not configured the app
says so plainly and the manager copies the approved text to send from
their own email — Dealership Brain never claims a message was sent
unless the SMTP server accepted it.
"""
import os
import re
import smtplib
from email.message import EmailMessage


def smtp_configured():
    return bool(os.environ.get("SMTP_HOST", "").strip())


def channel_name():
    return "smtp" if smtp_configured() else "not_configured"


def valid_email(addr):
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", (addr or "").strip()))


def send_email(to_addr, subject, body):
    """Send one plain-text email via the configured SMTP server.

    Returns (True, "") only when the server accepted the message;
    (False, reason) otherwise."""
    if not smtp_configured():
        return False, "no email channel configured"
    if not valid_email(to_addr):
        return False, "a valid customer email address is required"
    host = os.environ["SMTP_HOST"].strip()
    port = int(os.environ.get("SMTP_PORT", "587") or 587)
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "")
    sender = os.environ.get("SMTP_FROM", "").strip() or user
    if not sender:
        return False, "SMTP_FROM is not configured"
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to_addr.strip()
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        with smtplib.SMTP(host, port, timeout=10) as s:
            s.starttls()
            if user:
                s.login(user, password)
            s.send_message(msg)
    except Exception as e:
        return False, f"email could not be sent ({type(e).__name__})"
    return True, ""
