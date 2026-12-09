import datetime
import mimetypes
import os
import smtplib
from email.message import EmailMessage

from .config import expand_path
from .time_utils import local_timezone, replace_placeholders


def attachment_file(attachment):
    if isinstance(attachment, dict):
        return attachment["file"]
    if isinstance(attachment, str):
        return attachment
    raise TypeError("Unsupported attachment type")


def send_email(settings, message, attachments=None, headers=None,
              subject=None, smtp_factory=None, attachment_path=None):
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
    server = smtp_factory(settings.smtp_server, settings.smtp_port, timeout=10)
    if settings.debug:
        server.set_debuglevel(1)
    server.starttls()
    if settings.smtp_user or settings.smtp_password:
        server.login(settings.smtp_user, settings.smtp_password)
    server.sendmail(
        settings.mail_from,
        [item.strip() for item in settings.recipients.split(",") if item.strip()],
        email_message.as_string(),
    )
    server.quit()
