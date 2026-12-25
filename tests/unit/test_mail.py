"""common/mail.py: the smtp, log and memory backends."""

import logging
import smtplib
from pathlib import Path

import pytest

from supplier_service.common import mail
from supplier_service.common.mail import LOGO, outbox as mail_outbox, send_email


class FakeSMTP:
    """Stands in for smtplib.SMTP / SMTP_SSL and records what the code did with it."""

    instances: list["FakeSMTP"] = []
    fail_on: str | None = None  # "connect", "login" or "send"

    def __init__(self, host, port, timeout=None, context=None):
        if FakeSMTP.fail_on == "connect":
            raise ConnectionRefusedError("No connection could be made")
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.calls: list[str] = []
        self.logged_in_as = None
        self.sent = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append("quit")

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        if FakeSMTP.fail_on == "login":
            raise smtplib.SMTPAuthenticationError(535, b"Authentication failed")
        self.calls.append("login")
        self.logged_in_as = (user, password)

    def send_message(self, message):
        if FakeSMTP.fail_on == "send":
            raise smtplib.SMTPRecipientsRefused({message["To"]: (550, b"No such user")})
        self.calls.append("send")
        self.sent.append(message)


class FakeSSL(FakeSMTP):
    pass


@pytest.fixture
def smtp(shared_app, monkeypatch):
    """SMTP configured (STARTTLS on 587 with a login) and smtplib replaced by the fakes; returns their instances."""
    FakeSMTP.instances, FakeSMTP.fail_on = [], None
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSSL)
    for key, value in {
        "MAIL_BACKEND": "smtp", "MAIL_SMTP_HOST": "smtp.example.com", "MAIL_SMTP_PORT": 587,
        "MAIL_SMTP_USERNAME": "mailer", "MAIL_SMTP_PASSWORD": "app-password", "MAIL_SMTP_SECURITY": "starttls",
        "MAIL_FROM": "GodaamPe <accounts@example.com>", "MAIL_TIMEOUT_SECONDS": 7,
    }.items():
        monkeypatch.setitem(shared_app.config, key, value)
    with shared_app.app_context():
        yield FakeSMTP.instances


def test_starttls_upgrades_the_connection_then_logs_in_and_sends(smtp):
    assert send_email("asha@example.com", "Your code", "Hello Asha,\n\nYour code is 123456.\n") is True

    [connection] = smtp
    assert type(connection) is FakeSMTP
    assert (connection.host, connection.port, connection.timeout) == ("smtp.example.com", 587, 7)
    assert connection.calls == ["starttls", "login", "send", "quit"]
    assert connection.logged_in_as == ("mailer", "app-password")
    [message] = connection.sent
    assert message["From"] == "GodaamPe <accounts@example.com>"
    assert message["To"] == "asha@example.com"
    assert message["Subject"] == "Your code"
    assert message["Message-ID"].endswith("@example.com>")
    assert message["Date"]
    assert message.get_content_type() == "text/plain"
    assert message.get_content_charset() == "utf-8"
    assert message.get_content() == "Hello Asha,\n\nYour code is 123456.\n"


def test_ssl_connects_with_implicit_tls(smtp, shared_app, monkeypatch):
    monkeypatch.setitem(shared_app.config, "MAIL_SMTP_SECURITY", "ssl")
    monkeypatch.setitem(shared_app.config, "MAIL_SMTP_PORT", 465)

    assert send_email("asha@example.com", "Your code", "Body") is True

    [connection] = smtp
    assert type(connection) is FakeSSL
    assert connection.port == 465 and connection.context is not None
    assert connection.calls == ["login", "send", "quit"]  # already encrypted: no STARTTLS


def test_none_sends_in_the_clear_and_without_a_username_doesnt_log_in(smtp, shared_app, monkeypatch):
    monkeypatch.setitem(shared_app.config, "MAIL_SMTP_SECURITY", "none")
    monkeypatch.setitem(shared_app.config, "MAIL_SMTP_USERNAME", None)

    assert send_email("asha@example.com", "Your code", "Body") is True

    [connection] = smtp
    assert type(connection) is FakeSMTP
    assert connection.calls == ["send", "quit"]


def test_html_paragraphs_add_an_html_alternative_under_the_embedded_logo(smtp):
    text = "Hello Asha,\n\nYour code is 123456.\n"
    html = ["Hello Asha,", "Your code is <strong>123456</strong>."]
    assert send_email("asha@example.com", "Your code", text, html) is True

    [message] = smtp[0].sent
    assert message.get_content_type() == "multipart/alternative"
    plain, related = message.get_payload()
    assert (plain.get_content_type(), plain.get_content()) == ("text/plain", text)
    assert related.get_content_type() == "multipart/related"
    page, logo = related.get_payload()
    assert (page.get_content_type(), page.get_content_charset()) == ("text/html", "utf-8")
    document = page.get_content()
    assert "<title>Your code</title>" in document
    assert (
        '<p style="margin:0 0 16px 0;">Hello Asha,</p>\n'
        '<p style="margin:0 0 16px 0;">Your code is <strong>123456</strong>.</p>'
    ) in document
    # The picture the page shows is the logo carried in the email itself, not one fetched from the web.
    assert (logo.get_content_type(), logo.get_content_disposition()) == ("image/png", "inline")
    assert logo["Content-ID"].startswith("<") and logo["Content-ID"].endswith("@example.com>")
    assert f'<img src="cid:{logo["Content-ID"][1:-1]}" width="180" height="60" alt="GodaamPe"' in document
    assert logo.get_content() == LOGO == Path(mail.__file__).with_name("godaampe-logo.png").read_bytes()
    assert LOGO.startswith(b"\x89PNG\r\n\x1a\n")


def test_the_html_escapes_the_subject_in_its_title(smtp):
    send_email("asha@example.com", "Codes & <things>", "Body", ["Body"])
    page = smtp[0].sent[0].get_payload()[1].get_payload()[0]
    assert "<title>Codes &amp; &lt;things&gt;</title>" in page.get_content()


def test_text_beyond_ascii_is_sent_as_utf8(smtp):
    send_email("asha@example.com", "Your code", "Hello Āśā Vermā,\n")
    [message] = smtp[0].sent
    assert message.get_content_charset() == "utf-8"
    assert message.get_content() == "Hello Āśā Vermā,\n"


@pytest.mark.parametrize("failure", ["connect", "login", "send"])
def test_a_failure_is_logged_without_the_body_and_reported(smtp, caplog, failure):
    FakeSMTP.fail_on = failure
    with caplog.at_level(logging.ERROR, logger="supplier_service.common.mail"):
        assert send_email("asha@example.com", "Your code", "Your code is 123456.") is False
    assert "Email to asha@example.com (Your code) not sent through smtp.example.com:587." in caplog.text
    assert "123456" not in caplog.text


def test_the_log_backend_writes_the_plain_text_email_to_the_log(shared_app, monkeypatch, caplog):
    monkeypatch.setitem(shared_app.config, "MAIL_BACKEND", "log")
    with shared_app.app_context(), caplog.at_level(logging.WARNING, logger="supplier_service.common.mail"):
        assert send_email(
            "asha@example.com", "Your code", "Your code is 123456.", ["Your code is <strong>123456</strong>."]
        ) is True
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "Email not sent: MAIL_SMTP_HOST is not set. To: asha@example.com\nSubject: Your code\n\nYour code is 123456."
    )


def test_the_memory_backend_keeps_the_email(app, outbox):
    assert send_email("asha@example.com", "Your code", "Body") is True
    assert send_email("asha@example.com", "Your code", "Body", ("<b>Body</b>",)) is True
    assert outbox == [
        {"to": "asha@example.com", "subject": "Your code", "body": "Body", "html_paragraphs": None},
        {"to": "asha@example.com", "subject": "Your code", "body": "Body", "html_paragraphs": ["<b>Body</b>"]},
    ]
    assert mail_outbox(app) is outbox  # one list per app, in app.extensions
