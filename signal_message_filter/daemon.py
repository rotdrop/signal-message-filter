import datetime
import logging
import mimetypes
import os
import re
import shutil
import sqlite3
import time
import uuid
from dataclasses import replace
from email.utils import make_msgid

from .email import send_email
from .jsonrpc_client import SignalRpcClient, SignalRpcError, SignalRpcResponseError
from .nextcloud import NextcloudError
from .time_utils import local_timezone, replace_placeholders


log = logging.getLogger(__name__)
AUDIO_EXTENSIONS = {
    "audio/aac": ".aac", "audio/amr": ".amr", "audio/flac": ".flac",
    "audio/m4a": ".m4a", "audio/mp4": ".m4a", "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/wav": ".wav",
    "audio/webm": ".webm", "audio/x-wav": ".wav",
}


def _safe(value):
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(value))


def _header(headers, name):
    return next((value for key, value in headers.items() if key.lower() == name.lower()), None)


def _references(references, message_id):
    ids = re.findall(r"<[^<>\s]+>", references or "")
    ids.append(message_id)
    if len(ids) > 20:
        ids = ids[:1] + ids[-19:]
    return " ".join(ids)


def _identities(event, data, target, source, account):
    envelope = event.get("envelope") or {}
    if source == "receive":
        authors = {envelope.get(key) for key in ("sourceNumber", "sourceUuid", "source")}
        peers = authors
    else:
        authors = {account}
        envelope_authors = {envelope.get(key) for key in ("sourceNumber", "sourceUuid", "source")}
        if account in envelope_authors:
            authors.update(envelope_authors)
        peers = {data.get(key) for key in ("destinationNumber", "destinationUuid", "destination")}
    authors.discard(None)
    authors.discard("")
    if target.get("group_id"):
        conversations = {"group:" + target["group_id"]}
    elif target.get("note_to_self"):
        conversations = {"note-to-self"}
    else:
        conversations = {"direct:" + peer for peer in peers if peer}
    return conversations, authors


def _valid_attachment_id(value):
    return isinstance(value, str) and value not in ("", ".", "..") and not any(
        char in value for char in "/\\\0"
    )


def _is_voice_note(attachment):
    if not (attachment.get("contentType") or "").lower().startswith("audio/"):
        return False
    if "isVoiceNote" in attachment:
        return bool(attachment["isVoiceNote"])
    return not (attachment.get("filename") or attachment.get("fileName"))


def _extension(content_type, attachment_id):
    _, extension = os.path.splitext(attachment_id)
    if extension:
        return extension
    content_type = content_type.split(";")[0].strip().lower()
    return AUDIO_EXTENSIONS.get(content_type) or mimetypes.guess_extension(content_type) or ".audio"


class SignalMessageFilterDaemon:
    def __init__(self, settings, nextcloud=None, jobs=None,
                 client_factory=None, email_sender=send_email, clock=time.time,
                 history=None):
        self.settings = settings
        self.nextcloud = nextcloud
        self.jobs = jobs
        self.client_factory = client_factory or (
            lambda s: SignalRpcClient(s.rpc_socket, s.signal_number)
        )
        self.email_sender = email_sender
        self.clock = clock
        self.history = history
        self.signal_client = None
        self.warned_accounts = set()
        self.folders_ready = False
        self.contact_names = {}
        self.contacts_refresh_at = 0
        self.own_identifiers = None

    def run(self):
        self.signal_client = self.client_factory(self.settings)
        log.info("Connected to signal-cli")
        try:
            next_poll = 0.0
            while True:
                if time.monotonic() >= next_poll:
                    self.poll()
                    next_poll = time.monotonic() + self.settings.poll_interval
                event = self.signal_client.next_event(
                    max(0.0, next_poll - time.monotonic())
                )
                if event is not None:
                    self.handle_event(event)
        finally:
            self.signal_client.close()

    def _message_context(self, event):
        envelope = event.get("envelope") or {}
        data = envelope.get("dataMessage")
        if data:
            author = (envelope.get("sourceNumber") or envelope.get("sourceUuid")
                      or envelope.get("source"))
            peer = author
            source = "receive"
        else:
            data = (envelope.get("syncMessage") or {}).get("sentMessage")
            if not data:
                return None
            author = self.settings.signal_number
            peer = (data.get("destinationNumber") or data.get("destinationUuid")
                    or data.get("destination"))
            source = "sync"
            if not self.settings.include_own:
                return None

        if not data or data.get("isEndSession"):
            return None
        group = data.get("groupInfo") or {}
        group_id = group.get("groupId") or ""
        if group_id:
            if not self.settings.include_groups or group_id in self.settings.exclude_conversations:
                return None
            target = {"group_id": group_id}
            conversation_id = group_id
        elif (peer and peer != self.settings.signal_number
              and not (source == "sync" and data.get("destinationUuid")
                       and data["destinationUuid"] == envelope.get("sourceUuid"))):
            if peer in self.settings.exclude_conversations:
                return None
            target = {"recipient": peer}
            conversation_id = peer
        else:
            target = {"note_to_self": True}
            conversation_id = "note-to-self"
        if author in self.settings.exclude_senders:
            return None
        return data, target, author, conversation_id, source

    def _is_audio(self, attachment):
        content_type = (attachment.get("contentType") or "").lower()
        if not content_type.startswith("audio/"):
            return False
        if self.settings.transcribe == "audio":
            return True
        return _is_voice_note(attachment)

    def _attachment(self, raw):
        identifier = raw.get("id")
        if not _valid_attachment_id(identifier):
            raise SignalRpcError("Invalid or missing attachment ID")
        path = os.path.join(self.settings.attachment_path, identifier)
        attachment = {
            "file": path,
            "fileName": raw.get("filename") or "",
            "contentType": raw.get("contentType") or "application/octet-stream",
            "size": raw.get("size") if raw.get("size") is not None else os.path.getsize(path),
        }
        if "isVoiceNote" in raw:
            attachment["isVoiceNote"] = raw["isVoiceNote"]
        return attachment

    def _resolve_name(self, identifiers, matching_sender=None, stored_name=None):
        configured = next(
            (name for identifier, name in self.settings.contacts
             if identifier in identifiers and name), None,
        )
        if configured:
            return configured
        if identifiers and self.signal_client is not None:
            now = self.clock()
            if now >= self.contacts_refresh_at:
                self.contacts_refresh_at = now + 300
                try:
                    contacts = self.signal_client.list_contacts()
                except (SignalRpcError, OSError) as error:
                    log.warning("Cannot load signal-cli contacts: %s", error)
                else:
                    names = {}
                    for contact in contacts:
                        contact_ids = {contact.get("number"), contact.get("uuid")} - {None, ""}
                        profile = contact.get("profile") or {}
                        name = next(
                            (name for identifier, name in self.settings.contacts
                             if identifier in contact_ids and name), None,
                        ) or contact.get("name") or " ".join(
                            profile[key] for key in ("givenName", "familyName") if profile.get(key)
                        )
                        if name:
                            names.update((identifier, name) for identifier in contact_ids)
                    self.contact_names = names
            for identifier in identifiers:
                if identifier in self.contact_names:
                    return self.contact_names[identifier]
        return matching_sender or stored_name or "unknown"

    def _render_original(self, event, data, author, group_id, timestamp, parent=None):
        envelope = event.get("envelope") or {}
        sender_ids = {
            envelope[key] for key in ("sourceNumber", "sourceUuid", "source")
            if envelope.get(key)
        }
        sender_ids.add(author)
        sender_ids.discard(None)
        sender_name = self._resolve_name(sender_ids, envelope.get("sourceName"))
        message = data.get("message") or ""
        sections = [message] if message else []
        quote = data.get("quote") or {}
        quote_authors = {
            quote[key] for key in ("authorNumber", "authorUuid", "author") if quote.get(key)
        }
        quoted_author_name = self._resolve_name(
            quote_authors | sender_ids if quote_authors & sender_ids else quote_authors,
            sender_name if quote_authors & sender_ids and sender_name != "unknown" else None,
            parent[2] if parent else None,
        )
        replacements = {
            "{receiverId}": self.settings.signal_number,
            "{senderId}": author or "",
            "{senderName}": sender_name,
            "{groupId}": group_id,
            "{groupName}": (data.get("groupInfo") or {}).get("groupName") or "",
            "{timestamp}": datetime.datetime.fromtimestamp(
                timestamp / 1000, local_timezone()
            ).strftime(self.settings.time_format),
            "{timestampRaw}": str(timestamp),
            "{quotedAuthorId}": (quote.get("authorNumber") or quote.get("authorUuid")
                                 or quote.get("author") or ""),
            "{quotedAuthorName}": quoted_author_name,
            "{quotedMessageId}": str(quote.get("id") or ""),
        }
        rendered_quote = ""
        if quote.get("text"):
            rendered_quote = (
                replace_placeholders(self.settings.quote_heading, replacements).strip()
                + "\n" + "\n".join("> " + line for line in quote["text"].splitlines())
                + "\n\n"
            )
        text = (
            replace_placeholders(self.settings.body_heading, replacements).strip()
            + "\n\n" + rendered_quote + "\n\n".join(sections)
        )
        if self.settings.mail_signature:
            text += "\n\n-- \n" + replace_placeholders(
                self.settings.mail_signature, replacements
            )
        headers = self._configured_headers(replacements)
        return text, replacements, headers

    def _configured_headers(self, replacements):
        return {
            name: replace_placeholders(value, replacements)
            for name, value in self.settings.headers if value
        }

    def _spool_attachment(self, attachment, timestamp, index):
        identifier = attachment["file"].rsplit(os.sep, 1)[-1]
        content_type = attachment["contentType"]
        name = "{}-{}-{}{}".format(
            timestamp, index, _safe(os.path.splitext(identifier)[0]),
            _extension(content_type, identifier),
        )
        directory = os.path.expandvars(os.path.expanduser(self.settings.spool_dir))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        os.chmod(directory, 0o700)
        path = os.path.join(directory, name)
        shutil.copy2(attachment["file"], path)
        os.chmod(path, 0o600)
        return dict(attachment, file=path, fileName=name)

    def handle_event(self, event):
        account = event.get("account")
        if account and account != self.settings.signal_number:
            if account not in self.warned_accounts:
                log.warning("Ignoring notification for account %s", account)
                self.warned_accounts.add(account)
            return
        if event.get("exception"):
            log.warning("signal-cli receive error: %s", event["exception"])
        context = self._message_context(event)
        if context is None:
            return
        data, target, author, conversation_id, source = context
        timestamp = data.get("timestamp") or (event.get("envelope") or {}).get("timestamp")
        if not timestamp:
            log.warning("Ignoring message without timestamp")
            return
        group_id = (data.get("groupInfo") or {}).get("groupId") or ""

        attachments = []
        for raw in data.get("attachments") or []:
            try:
                attachments.append(self._attachment(raw))
            except (SignalRpcError, OSError) as error:
                log.warning("Cannot stage attachment: %s", error)

        conversations, authors = _identities(
            event, data, target, source, self.settings.signal_number
        )
        quote = data.get("quote") or {}
        quote_authors = ({quote["authorUuid"]} if quote.get("authorUuid") else {
            quote.get(key) for key in ("authorNumber", "author") if quote.get(key)
        })
        quote_group = quote.get("groupId")
        parent = None
        if (self.settings.send_mail and self.history is not None and quote.get("id")
                and quote_authors and (not quote_group or quote_group == group_id)):
            peer_uuid = ((event.get("envelope") or {}).get("sourceUuid")
                         if source == "receive" else data.get("destinationUuid"))
            lookup_conversations = (
                {"direct:" + peer_uuid}
                if target.get("recipient") and peer_uuid else conversations
            )
            try:
                parent = self.history.find(
                    self.settings.signal_number, quote["id"], lookup_conversations, quote_authors
                )
            except sqlite3.Error as error:
                log.error("Cannot look up email threading history: %s", error)
        text, replacements, headers = self._render_original(
            event, data, author, group_id, timestamp, parent
        )
        audio = (
            [item for item in attachments if self._is_audio(item)]
            if self.settings.transcription_enabled else []
        )
        original_message_id = None
        original_email_sent = False
        original_references = ""
        if self.settings.send_mail:
            original_message_id = _header(headers, "Message-ID")
            if not original_message_id:
                original_message_id = make_msgid()
                headers = {name: value for name, value in headers.items()
                           if name.lower() != "message-id"}
                headers["Message-ID"] = original_message_id
            if parent:
                parent_id, parent_references, _ = parent
                configured_reply = _header(headers, "In-Reply-To")
                if configured_reply is None:
                    headers["In-Reply-To"] = parent_id
                if (_header(headers, "References") is None
                        and (configured_reply is None or configured_reply == parent_id)):
                    headers["References"] = _references(parent_references, parent_id)
            original_references = _header(headers, "References") or ""
            try:
                subject = self.settings.mail_subject
                if self.settings.mail_subject_voice and any(
                    _is_voice_note(item) for item in data.get("attachments") or []
                ):
                    subject = self.settings.mail_subject_voice
                mail_settings = replace(
                    self.settings,
                    mail_from=replace_placeholders(
                        self.settings.mail_from, replacements
                    ),
                    mail_subject=replace_placeholders(
                        subject, replacements
                    ),
                )
                self.email_sender(
                    mail_settings, text, attachments, headers=headers
                )
                original_email_sent = True
            except Exception as error:
                log.error("Cannot forward original message: %s", error)
            if original_email_sent and self.history is not None:
                try:
                    self.history.put(
                        self.settings.signal_number, timestamp, conversations, authors,
                        original_message_id, original_references,
                        replacements["{senderName}"] if replacements["{senderName}"] != "unknown" else "",
                    )
                except sqlite3.Error as error:
                    log.error("Cannot save email threading history: %s", error)

        if self.settings.autoreply and not self.settings.no_autoreply:
            try:
                self.signal_client.send_message(
                    recipient=target.get("recipient"),
                    group_id=target.get("group_id"),
                    note_to_self=target.get("note_to_self", False),
                    message=self.settings.autoreply,
                )
            except SignalRpcResponseError as error:
                log.error("Cannot send autoreply: %s", error)

        if not self.settings.transcription_enabled:
            self._delete_originals(attachments)
            return

        count = len(audio)
        for index, attachment in enumerate(audio, start=1):
            identifier = os.path.basename(attachment["file"])
            key = "{}-{}".format(timestamp, identifier)
            if self.jobs is not None and key in self.jobs:
                continue
            try:
                staged = self._spool_attachment(attachment, timestamp, index)
            except OSError as error:
                log.error("Cannot stage audio attachment %s: %s", identifier, error)
                continue
            job = {
                "key": key,
                "originalAttachment": attachment["file"],
                "audio": staged["file"],
                "name": staged["fileName"],
                "contentType": staged["contentType"],
                "remote": "{}/{}".format(
                    self.settings.upload_folder.strip("/"), staged["fileName"]
                ),
                "uploaded": False,
                "customId": uuid.uuid4().hex,
                "created": self.clock(),
                "target": target,
                "conversation": conversation_id,
                "conversations": sorted(conversations),
                "source": source,
                "quoteTimestamp": timestamp,
                "quoteAuthor": author,
                "sender": author,
                "groupId": group_id,
                "groupName": replacements["{groupName}"],
                "senderName": replacements["{senderName}"],
                "timestamp": timestamp,
                "timestampText": replacements["{timestamp}"],
                "index": index,
                "count": count,
                "originalEmailSent": original_email_sent,
                "originalMessageId": original_message_id,
                "originalReferences": original_references,
                "transcriptMessageId": make_msgid(),
                "signalSent": False,
                "emailSent": False,
            }
            if self.jobs is not None:
                self.jobs.put(key, job)
            self._upload(key, job)

    def _ensure_folders(self):
        if self.nextcloud and not self.folders_ready:
            self.nextcloud.ensure_folder(self.settings.upload_folder)
            self.folders_ready = True

    def _upload(self, key, job):
        if job["uploaded"]:
            return
        try:
            with open(job["audio"], "rb") as stream:
                data = stream.read()
            self._ensure_folders()
            self.nextcloud.upload(job["remote"], data, job["contentType"])
        except NextcloudError as error:
            log.warning("Upload of %s failed, will retry: %s", job["remote"], error)
            return
        except OSError as error:
            log.warning("Cannot read staged audio %s: %s", job["audio"], error)
            return
        job["uploaded"] = True
        if self.jobs:
            self.jobs.put(key, job)

    def _schedule(self, key, job):
        if "fileId" not in job:
            job["fileId"] = self.nextcloud.file_id(job["remote"])
            if self.jobs:
                self.jobs.put(key, job)
        tasks = self.nextcloud.find_tasks(job["customId"])
        if tasks:
            task = min(tasks, key=lambda item: item["id"])
        else:
            task = self.nextcloud.schedule_task(job["fileId"], job["customId"])
        task_id = task.get("id")
        if type(task_id) is not int or task_id <= 0:
            raise NextcloudError("Invalid scheduled task ID")
        job["taskId"] = task_id
        if self.jobs:
            self.jobs.put(key, job)

    def _transcript_replacements(self, job):
        return {
            "{senderId}": job["sender"] or "",
            "{senderName}": job["senderName"],
            "{groupId}": job.get("groupId", ""),
            "{groupName}": job.get("groupName", ""),
            "{conversationId}": job["conversation"],
            "{timestamp}": job["timestampText"],
            "{timestampRaw}": str(job["timestamp"]),
            "{quotedAuthorId}": job["quoteAuthor"] or "",
            "{quotedAuthorName}": job["senderName"],
            "{quotedMessageId}": str(job["quoteTimestamp"]),
            "{replyAuthorId}": self.settings.signal_number,
            "{receiverId}": self.settings.signal_number,
        }

    def _render_transcript_email(self, job, transcript, replacements):
        heading = replace_placeholders(self.settings.transcript_body_heading, replacements)
        quote_heading = replace_placeholders(
            self.settings.transcript_quote_heading, replacements
        )
        transcript_heading = replace_placeholders(
            self.settings.transcript_text_heading, replacements
        ).strip()
        transcript_text = "\n".join(filter(None, (transcript_heading, transcript)))
        text = "\n\n".join(
            part for part in (heading.strip(), quote_heading.strip(), transcript_text)
            if part
        )
        if self.settings.transcript_mail_signature:
            text += "\n\n-- \n" + replace_placeholders(
                self.settings.transcript_mail_signature, replacements
            )
        return text

    def _deliver_transcript(self, key, job, transcript):
        if not job.get("signalSent"):
            text = self.settings.reply_template.format(
                transcript=transcript,
                part=" ({}/{})".format(job["index"], job["count"]) if job["count"] > 1 else "",
                index=job["index"],
                count=job["count"],
                senderName=job["senderName"],
                senderId=job["sender"] or "",
                timestamp=job["timestampText"],
            )
            try:
                target = job["target"]
                sent_timestamp = self.signal_client.send_message(
                    recipient=target.get("recipient"),
                    group_id=target.get("group_id"),
                    note_to_self=target.get("note_to_self", False),
                    message=text,
                    quote_timestamp=job["quoteTimestamp"] if self.settings.quote else None,
                    quote_author=job["quoteAuthor"] if self.settings.quote else None,
                )
                job["signalSent"] = True
                if type(sent_timestamp) is int and sent_timestamp > 0:
                    job["signalTimestamp"] = sent_timestamp
                else:
                    log.warning("Cannot record transcript threading for %s: "
                                "send response has no valid timestamp", key)
                if self.jobs:
                    self.jobs.put(key, job)
            except SignalRpcResponseError as error:
                log.error("Cannot send transcript for %s: %s", key, error)

        if not job.get("emailSent") and self.settings.send_mail:
            try:
                replacements = self._transcript_replacements(job)
                headers = {
                    name: value
                    for name, value in self._configured_headers(replacements).items()
                    if name.lower() not in ("message-id", "in-reply-to", "references")
                }
                if job.get("transcriptMessageId"):
                    headers["Message-ID"] = job["transcriptMessageId"]
                if job.get("originalMessageId"):
                    headers["In-Reply-To"] = job["originalMessageId"]
                    headers["References"] = _references(
                        job.get("originalReferences", ""), job["originalMessageId"]
                    )
                delivery_options = {}
                if self.settings.encrypt_mail:
                    def record_delivery(recipient, outcome):
                        job.setdefault("emailDeliveries", {})[recipient] = outcome
                        if self.jobs:
                            self.jobs.put(key, job)

                    delivery_options = {
                        "delivered_recipients": job.get("emailDeliveries", {}),
                        "on_delivery": record_delivery,
                    }
                self.email_sender(
                    replace(self.settings, mail_from=replace_placeholders(
                        self.settings.mail_from, replacements
                    )),
                    self._render_transcript_email(job, transcript, replacements),
                    [],
                    headers=headers,
                    subject=replace_placeholders(
                        self.settings.transcript_email_subject, replacements
                    ),
                    **delivery_options,
                )
                job["emailSent"] = True
                if self.jobs:
                    self.jobs.put(key, job)
            except Exception as error:
                log.error("Cannot email transcript for %s: %s", key, error)
        elif not self.settings.send_mail:
            job["emailSent"] = True

        if (self.history is not None and job.get("signalTimestamp")
                and job.get("emailSent") and self.settings.send_mail
                and job.get("transcriptMessageId") and not job.get("historySaved")):
            if self.own_identifiers is None:
                try:
                    self.own_identifiers = self.signal_client.account_identifiers()
                except (SignalRpcError, OSError) as error:
                    log.error("Cannot resolve transcript author for %s: %s", key, error)
                    return
            target = job["target"]
            conversations = job.get("conversations") or (
                ["group:" + target["group_id"]] if target.get("group_id") else
                ["note-to-self"] if target.get("note_to_self") else
                ["direct:" + target["recipient"]]
            )
            references = (
                _references(job.get("originalReferences", ""), job["originalMessageId"])
                if job.get("originalMessageId") else ""
            )
            try:
                self.history.put(
                    self.settings.signal_number, job["signalTimestamp"], conversations,
                    self.own_identifiers, job["transcriptMessageId"], references,
                )
            except sqlite3.Error as error:
                log.error("Cannot save transcript threading history for %s: %s", key, error)
                return
            job["historySaved"] = True
            if self.jobs:
                self.jobs.put(key, job)

        if job.get("signalSent") and job.get("emailSent"):
            job["completed"] = True
            if self.jobs:
                self.jobs.put(key, job)

    def _cleanup(self, key, job):
        if not self.settings.cleanup:
            if self.jobs:
                self.jobs.remove(key)
            return
        for flag, action in (
            ("taskDeleted", lambda: self.nextcloud.delete_task(job["taskId"])),
            ("audioDeleted", lambda: self.nextcloud.delete(job["remote"])),
        ):
            if not job.get(flag):
                try:
                    action()
                except NextcloudError as error:
                    log.warning("Cleanup of %s failed, will retry: %s", key, error)
                    return
                job[flag] = True
                if self.jobs:
                    self.jobs.put(key, job)
        try:
            os.unlink(job["audio"])
        except FileNotFoundError:
            pass
        if self.jobs:
            self.jobs.remove(key)
        self._delete_original(job)

    def _delete_original(self, job):
        if not self.settings.delete_attachments:
            return
        original = job.get("originalAttachment")
        if not original:
            return
        try:
            os.remove(original)
        except FileNotFoundError:
            pass
        except OSError as error:
            log.warning("Cannot delete original attachment %s: %s", original, error)

    def _delete_originals(self, attachments):
        if not self.settings.delete_attachments:
            return
        for attachment in attachments:
            try:
                os.remove(attachment["file"])
            except FileNotFoundError:
                pass
            except OSError as error:
                log.warning("Cannot delete attachment %s: %s", attachment["file"], error)

    def poll(self):
        if not self.settings.transcription_enabled or not self.jobs:
            return
        for key, job in self.jobs.items():
            if job.get("completed"):
                self._cleanup(key, job)
                continue
            if job.get("failed"):
                continue
            if self.clock() - job["created"] > self.settings.transcript_timeout:
                job["failed"] = True
                job["failure"] = "no transcript within {}s".format(
                    self.settings.transcript_timeout
                )
                self.jobs.put(key, job)
                continue
            if not job["uploaded"]:
                self._upload(key, job)
                if not job["uploaded"]:
                    continue
            try:
                if "taskId" not in job:
                    self._schedule(key, job)
                task = self.nextcloud.get_task(job["taskId"])
            except NextcloudError as error:
                if error.status == 404 and "taskId" in job:
                    job["failed"] = True
                    job["failure"] = "Nextcloud task not found"
                    self.jobs.put(key, job)
                else:
                    log.warning("Cannot process transcription for %s: %s", key, error)
                continue
            status = task.get("status")
            if status in ("STATUS_SCHEDULED", "STATUS_RUNNING"):
                continue
            if status in ("STATUS_FAILED", "STATUS_CANCELLED"):
                job["failed"] = True
                job["failure"] = "{}: {}".format(
                    status, task.get("userFacingErrorMessage") or "no details"
                )
                self.jobs.put(key, job)
                continue
            if status != "STATUS_SUCCESSFUL":
                continue
            output = task.get("output")
            transcript = output.get("output") if isinstance(output, dict) else None
            if not isinstance(transcript, str) or not transcript.strip():
                job["failed"] = True
                job["failure"] = "empty or invalid transcript"
                self.jobs.put(key, job)
                continue
            job["transcript"] = transcript.strip()
            self.jobs.put(key, job)
            self._deliver_transcript(key, job, job["transcript"])
