"""Sending email: UTF-8, through the backend config.py's MAIL_BACKEND names.

An email is plain text. When the caller also gives its paragraphs as HTML, it gets an HTML alternative too: the
GodaamPe logo with its tagline (godaampe-logo.png, embedded in the email; eng/Generate-EmailLogo.ps1 makes it) above
those paragraphs. Clients that show HTML show that; the rest show the text.

- smtp: through MAIL_SMTP_HOST, with STARTTLS, implicit TLS or neither (MAIL_SMTP_SECURITY), logging in when
  MAIL_SMTP_USERNAME is set.
- log: nothing is sent; the plain-text email is written to the log as a warning. This is the default when
  MAIL_SMTP_HOST isn't set, so a developer can read verification codes in the service's output.
- memory: appended to outbox(app), for the tests.
"""

import logging
import smtplib
import ssl
from collections.abc import Sequence
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from html import escape
from pathlib import Path

from flask import Flask, current_app

log = logging.getLogger(__name__)

# Read at start-up, so a missing file stops the service instead of the first email.
LOGO = Path(__file__).with_name("godaampe-logo.png").read_bytes()
LOGO_WIDTH, LOGO_HEIGHT = 180, 60  # CSS pixels; the PNG has three times as many for high-DPI screens


def send_email(to: str, subject: str, body: str, html_paragraphs: Sequence[str] | None = None) -> bool:
    """Sends one email: `body` as plain text and, when given, `html_paragraphs` (already escaped HTML, one string per
    paragraph) under the GodaamPe logo as its HTML alternative. False when it couldn't be handed to the SMTP server
    (the error is logged, not the body)."""
    config = current_app.config
    backend = config["MAIL_BACKEND"]
    if backend == "memory":
        outbox(current_app).append(
            {"to": to, "subject": subject, "body": body,
             "html_paragraphs": list(html_paragraphs) if html_paragraphs is not None else None}
        )
        return True
    if backend == "log":
        log.warning("Email not sent: MAIL_SMTP_HOST is not set. To: %s\nSubject: %s\n\n%s", to, subject, body)
        return True
    return _send_smtp(config, _message(config["MAIL_FROM"], to, subject, body, html_paragraphs))


def outbox(app: Flask) -> list[dict]:
    """The emails the memory backend "sent", oldest first: {"to", "subject", "body", "html_paragraphs"} each."""
    return app.extensions.setdefault("mail_outbox", [])


def _message(sender: str, to: str, subject: str, body: str, html_paragraphs: Sequence[str] | None) -> EmailMessage:
    # The sender's domain rather than make_msgid()'s default, which looks up this machine's name (slow on some hosts).
    domain = parseaddr(sender)[1].rpartition("@")[2] or "localhost"
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message["Date"] = formatdate(usegmt=True)
    message["Message-ID"] = make_msgid(domain=domain)
    message.set_content(body, charset="utf-8")
    if html_paragraphs is not None:
        logo_cid = make_msgid("godaampe-logo", domain=domain)
        message.add_alternative(_html(subject, html_paragraphs, logo_cid[1:-1]), subtype="html", charset="utf-8")
        # Inline: shown where the HTML puts it, not listed as an attachment.
        message.get_payload()[1].add_related(
            LOGO, "image", "png", cid=logo_cid, disposition="inline", filename="godaampe-logo.png"
        )
    return message


def _html(subject: str, paragraphs: Sequence[str], logo_cid: str) -> str:
    """The HTML alternative: the logo, then the paragraphs, on a white card. Tables and inline styles, which every
    email client keeps."""
    text = "\n".join(f'<p style="margin:0 0 16px 0;">{paragraph}</p>' for paragraph in paragraphs)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(subject)}</title>
</head>
<body style="margin:0;padding:0;background-color:#f3f4f4;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#f3f4f4;">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:560px;background-color:#ffffff;border-radius:8px;">
<tr><td style="padding:28px 32px 12px 32px;"><img src="cid:{logo_cid}" width="{LOGO_WIDTH}" height="{LOGO_HEIGHT}" alt="GodaamPe" style="display:block;border:0;outline:none;text-decoration:none;"></td></tr>
<tr><td style="padding:12px 32px 12px 32px;font-family:'Segoe UI',Roboto,Helvetica,Arial,sans-serif;font-size:15px;line-height:22px;color:#1f282c;">
{text}
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>
"""


def _send_smtp(config, message: EmailMessage) -> bool:
    host, port = config["MAIL_SMTP_HOST"], config["MAIL_SMTP_PORT"]
    security, timeout = config["MAIL_SMTP_SECURITY"], config["MAIL_TIMEOUT_SECONDS"]
    try:
        if security == "ssl":
            connection = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl.create_default_context())
        else:
            connection = smtplib.SMTP(host, port, timeout=timeout)
        with connection:
            if security == "starttls":
                connection.starttls(context=ssl.create_default_context())
            if config["MAIL_SMTP_USERNAME"]:
                connection.login(config["MAIL_SMTP_USERNAME"], config["MAIL_SMTP_PASSWORD"] or "")
            connection.send_message(message)
    except (smtplib.SMTPException, OSError):
        log.exception("Email to %s (%s) not sent through %s:%s.", message["To"], message["Subject"], host, port)
        return False
    return True
