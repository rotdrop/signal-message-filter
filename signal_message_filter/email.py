import logging
import mimetypes
import os
import smtplib
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses

from .gpg import EncryptionError, encrypt_message


log = logging.getLogger(__name__)


def _encrypted_message(original, recipient, key_file):
    content = EmailMessage(policy=policy.SMTP)
    for name, value in original.items():
        if name.lower().startswith("content-") or name.lower() == "mime-version":
            content[name] = value
    content.set_payload(original.get_payload())
    ciphertext = encrypt_message(content.as_bytes(), key_file)
    encrypted = EmailMessage(policy=policy.SMTP)
    for name, value in original.items():
        if not name.lower().startswith("content-") and name.lower() not in (
            "mime-version", "to", "cc", "bcc",
        ):
            encrypted[name] = value
    encrypted["To"] = recipient
    encrypted.set_type("multipart/encrypted")
    encrypted.set_param("protocol", "application/pgp-encrypted")
    version = EmailMessage(policy=policy.SMTP)
    version.set_type("application/pgp-encrypted")
    version.set_payload("Version: 1\r\n")
    payload = EmailMessage(policy=policy.SMTP)
    payload.set_type("application/octet-stream")
    payload.add_header("Content-Disposition", "inline", filename="encrypted.asc")
    payload.set_payload(ciphertext.decode("ascii"))
    encrypted.attach(version)
    encrypted.attach(payload)
    return encrypted


def _notification(sender, recipient, reason):
    notification = EmailMessage(policy=policy.SMTP)
    notification["From"] = sender
    notification["To"] = recipient
    notification["Subject"] = "Email encryption could not be completed"
    notification.set_content(
        "The message body and attachments could not be encrypted for your address.\n\n"
        + reason + "\n\n"
        "No original message content or attachments are included in this notification.\n"
        "Please contact the forwarding service administrator.\n"
    )
    return notification


def _send(settings, email_message, recipients, smtp_factory, on_sent=None):
    server = smtp_factory(settings.smtp_server, settings.smtp_port, timeout=10)
    try:
        if settings.debug:
            server.set_debuglevel(1)
        server.starttls()
        if settings.smtp_user or settings.smtp_password:
            server.login(settings.smtp_user, settings.smtp_password)
        refused = server.sendmail(settings.mail_from, recipients, email_message.as_string())
        if refused and on_sent is not None:
            raise smtplib.SMTPRecipientsRefused(refused)
        if on_sent is not None:
            on_sent()
    except BaseException:
        server.close()
        raise
    try:
        server.quit()
    except (smtplib.SMTPException, OSError) as error:
        log.warning("SMTP cleanup failed after delivery: %s", error)
        server.close()


def attachment_file(attachment):
    if isinstance(attachment, dict):
        return attachment["file"]
    if isinstance(attachment, str):
        return attachment
    raise TypeError("Unsupported attachment type")


def send_email(settings, message, attachments=None, headers=None,
              subject=None, smtp_factory=None, attachment_path=None,
              delivered_recipients=None, on_delivery=None):
    email_message = EmailMessage()
    email_message["From"] = settings.mail_from
    email_message["To"] = settings.recipients
    email_message["Subject"] = subject or settings.mail_subject
    for name, value in (headers or {}).items():
        email_message[name] = value
    email_message.set_content(message)

    for attachment in attachments or []:
        path = attachment_file(attachment)
        size_mb = os.path.getsize(path) / 1024.0 / 1024.0
        if size_mb > settings.max_attachment_size:
            continue
        content_type = (
            attachment.get("contentType", "application/octet-stream")
            if isinstance(attachment, dict)
            else (mimetypes.guess_type(path)[0] or "application/octet-stream")
        )
        maintype, subtype = content_type.split("/", 1)
        filename = (attachment.get("fileName") if isinstance(attachment, dict)
                    else os.path.basename(path))
        with open(path, "rb") as stream:
            email_message.add_attachment(
                stream.read(), maintype=maintype, subtype=subtype,
                filename=filename or os.path.basename(path),
            )

    smtp_factory = smtp_factory or smtplib.SMTP
    if not settings.encrypt_mail:
        _send(
            settings, email_message,
            [item.strip() for item in settings.recipients.split(",") if item.strip()],
            smtp_factory,
        )
        return

    recipients = list(dict.fromkeys(
        address.casefold() for _, address in getaddresses([settings.recipients]) if address
    ))
    if not recipients:
        raise ValueError("No email recipients are configured")
    keys = dict(settings.gpg_keys)
    deliveries = dict(delivered_recipients or {})
    failures = []
    for recipient in recipients:
        if recipient in deliveries:
            continue
        try:
            outgoing = _encrypted_message(email_message, recipient, keys.get(recipient))
            outcome = "encrypted"
        except EncryptionError as error:
            log.warning("Cannot encrypt email for %s: %s", recipient, error)
            outgoing = _notification(settings.mail_from, recipient, str(error))
            outcome = "notification"

        def record_delivery():
            deliveries[recipient] = outcome
            if on_delivery is not None:
                on_delivery(recipient, outcome)

        try:
            _send(settings, outgoing, [recipient], smtp_factory, record_delivery)
        except (smtplib.SMTPException, OSError) as error:
            log.error("Cannot deliver email to %s: %s", recipient, error)
            failures.append(recipient)
    if failures:
        raise smtplib.SMTPException("Email delivery failed for: " + ", ".join(failures))
    return deliveries
