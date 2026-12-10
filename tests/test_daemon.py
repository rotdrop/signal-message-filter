import datetime
import smtplib
import tempfile
import unittest
from email import policy
from email.parser import Parser
from pathlib import Path
from unittest.mock import patch

from signal_message_filter.config import Settings
from signal_message_filter.daemon import SignalMessageFilterDaemon
from signal_message_filter.jobs import JobStore


class FakeSignalClient:
    def __init__(self):
        self.sent = []

    def send_message(self, **kwargs):
        self.sent.append(kwargs)
        return 1700000001000 + len(self.sent)

    def list_contacts(self):
        return []


class FakeEmail:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))


class DaemonDeliveryTests(unittest.TestCase):
    def test_encrypted_transcript_retries_only_unsent_recipients_after_restart(self):
        attempts = []

        class SMTP:
            def __init__(self, *args, **kwargs):
                pass

            def starttls(self):
                pass

            def sendmail(self, sender, recipients, text):
                attempts.append(recipients[0])
                if recipients[0] == "bob@example.com" and attempts.count(recipients[0]) == 1:
                    raise smtplib.SMTPRecipientsRefused({recipients[0]: (450, b"Try again")})
                return {}

            def quit(self):
                pass

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(
                signal_number="+123", mail_from="bot@example.com",
                recipients="alice@example.com,bob@example.com", encrypt_mail=True,
                smtp_server="smtp.example.com", state_file=str(Path(directory) / "jobs.json"),
            )
            jobs = JobStore(settings.state_file)
            job = {
                "target": {"recipient": "+456"}, "conversation": "+456",
                "sender": "+456", "senderName": "Alice", "timestamp": 1700000000000,
                "timestampText": "2023-11-14", "quoteTimestamp": 1700000000000,
                "quoteAuthor": "+456", "index": 1, "count": 1,
                "signalSent": False, "emailSent": False,
            }
            jobs.put("job", job)
            daemon = SignalMessageFilterDaemon(settings, jobs=jobs)
            daemon.signal_client = FakeSignalClient()
            with patch("signal_message_filter.email.smtplib.SMTP", SMTP):
                daemon._deliver_transcript("job", job, "Private transcript")
                self.assertFalse(job["emailSent"])
                self.assertEqual(job["emailDeliveries"], {"alice@example.com": "notification"})
                self.assertNotIn("completed", job)
                reloaded = JobStore(settings.state_file)
                pending = dict(reloaded.items())["job"]
                restarted = SignalMessageFilterDaemon(settings, jobs=reloaded)
                restarted.signal_client = FakeSignalClient()
                restarted._deliver_transcript("job", pending, "Private transcript")
            self.assertEqual(attempts, ["alice@example.com", "bob@example.com", "bob@example.com"])
            self.assertTrue(pending["completed"])
            self.assertEqual(pending["emailDeliveries"], {
                "alice@example.com": "notification", "bob@example.com": "notification",
            })
            self.assertEqual(len(daemon.signal_client.sent), 1)
            self.assertEqual(restarted.signal_client.sent, [])

    def test_original_multiline_quote_keeps_transcript_separate_from_reply(self):
        cases = [
            ("Transcript from Alice:\nHello world.",
             "> Transcript from Alice:\n> Hello world."),
            ("Transcript from Alice:\n\nHello world.\n> Earlier quote",
             "> Transcript from Alice:\n> \n> Hello world.\n> > Earlier quote"),
            ("Transcript from Alice:\r\nHello world.\r\n",
             "> Transcript from Alice:\n> Hello world."),
        ]
        for quoted_text, expected in cases:
            with self.subTest(quoted_text=quoted_text):
                email = FakeEmail()
                daemon = SignalMessageFilterDaemon(
                    Settings(signal_number="+123", quote_heading="Gateway wrote:"),
                    email_sender=email,
                )
                daemon.handle_event({
                    "envelope": {
                        "sourceNumber": "+456",
                        "dataMessage": {
                            "timestamp": 1700000000000,
                            "message": "A reply",
                            "quote": {
                                "authorNumber": "+123",
                                "id": 1699999999000,
                                "text": quoted_text,
                            },
                        },
                    },
                })
                self.assertIn(
                    "Gateway wrote:\n" + expected + "\n\nA reply",
                    email.calls[0][0][1],
                )

    def test_original_quote_resolves_author_without_misattributing_other_senders(self):
        cases = [
            ("sender number", {"authorNumber": "+456"}, (), "Alice (+456)"),
            ("sender UUID", {"authorUuid": "alice-uuid"}, (), "Alice (alice-uuid)"),
            ("legacy author", {"author": "+456"}, (), "Alice (+456)"),
            ("sender contact", {"authorUuid": "alice-uuid"},
             (("+456", "Configured Alice"),), "Configured Alice (alice-uuid)"),
            ("other contact", {"authorNumber": "+789", "authorUuid": "bob-uuid"},
             (("+789", "Bob"),), "Bob (+789)"),
            ("UUID contact", {"authorNumber": "+789", "authorUuid": "bob-uuid"},
             (("bob-uuid", "Bob"),), "Bob (+789)"),
            ("other author", {"authorNumber": "+789"}, (), "unknown (+789)"),
            ("missing author", {}, (), "unknown ()"),
        ]
        for label, quote_author, contacts, expected in cases:
            with self.subTest(label=label):
                email = FakeEmail()
                daemon = SignalMessageFilterDaemon(
                    Settings(
                        signal_number="+123", contacts=contacts,
                        quote_heading="{quotedAuthorName} ({quotedAuthorId}) wrote:",
                    ),
                    email_sender=email,
                )
                daemon.handle_event({
                    "envelope": {
                        "sourceNumber": "+456",
                        "sourceUuid": "alice-uuid",
                        "sourceName": "Alice",
                        "dataMessage": {
                            "timestamp": 1700000000000,
                            "message": "A reply",
                            "quote": dict(quote_author, id=1699999999000, text="Original"),
                        },
                    },
                })
                self.assertIn(
                    expected + " wrote:\n> Original\n\nA reply",
                    email.calls[0][0][1],
                )

    def test_voice_subject_selection_and_fallback(self):
        cases = [
            ("voice flag", [{"id": "a", "size": 1, "contentType": "audio/ogg",
                             "isVoiceNote": True}], "Voice from Alice", "Voice from {senderName}"),
            ("mixed", [{"id": "a", "size": 1, "contentType": "image/png"},
                       {"id": "b", "size": 1, "contentType": "audio/ogg",
                        "isVoiceNote": True}], "Voice from Alice", "Voice from {senderName}"),
            ("legacy voice", [{"id": "a", "size": 1, "contentType": "audio/ogg"}],
             "Voice from Alice", "Voice from {senderName}"),
            ("named audio", [{"id": "a", "size": 1, "contentType": "audio/ogg",
                              "filename": "song.ogg"}], "Message from Alice", "Voice from {senderName}"),
            ("explicit non-voice", [{"id": "a", "size": 1, "contentType": "audio/ogg",
                                     "isVoiceNote": False}], "Message from Alice", "Voice from {senderName}"),
            ("non-audio flag", [{"id": "a", "size": 1, "contentType": "image/png",
                                 "isVoiceNote": True}], "Message from Alice", "Voice from {senderName}"),
            ("text", [], "Message from Alice", "Voice from {senderName}"),
            ("fallback", [{"id": "a", "size": 1, "contentType": "audio/ogg",
                           "isVoiceNote": True}], "Message from Alice", ""),
        ]
        for label, attachments, expected, voice_subject in cases:
            with self.subTest(label=label):
                settings = Settings(
                    signal_number="+123",
                    mail_subject="Message from {senderName}",
                    mail_subject_voice=voice_subject,
                    transcribe="audio",
                )
                email = FakeEmail()
                daemon = SignalMessageFilterDaemon(settings, email_sender=email)
                daemon.handle_event({
                    "account": "+123",
                    "envelope": {
                        "sourceNumber": "+456",
                        "sourceName": "Alice",
                        "dataMessage": {
                            "timestamp": 1700000000000,
                            "attachments": attachments,
                        },
                    },
                })
                self.assertEqual(email.calls[0][0][0].mail_subject, expected)

    def test_voice_only_transcription_respects_normalized_filename(self):
        daemon = SignalMessageFilterDaemon(Settings(signal_number="+123"))
        audio = daemon._attachment({
            "id": "audio", "size": 1, "contentType": "audio/ogg",
            "filename": "song.ogg",
        })
        self.assertFalse(daemon._is_audio(audio))

    def test_original_email_expands_sender_and_subject_templates(self):
        settings = Settings(
            signal_number="+123",
            send_mail=True,
            mail_from="signal+{senderId}@example.com",
            mail_subject="Message from {senderName} at {timestampRaw}",
            recipients="to@example.com",
            smtp_server="smtp.example.com",
        )
        email = FakeEmail()
        daemon = SignalMessageFilterDaemon(
            settings, jobs=None, email_sender=email
        )
        daemon.signal_client = FakeSignalClient()

        daemon.handle_event({
            "account": "+123",
            "envelope": {
                "sourceNumber": "+456",
                "sourceName": "Alice",
                "dataMessage": {
                    "timestamp": 1700000000000,
                    "message": "Hello",
                },
            },
        })

        mail_settings = email.calls[0][0][0]
        self.assertEqual(mail_settings.mail_from, "signal++456@example.com")
        self.assertEqual(
            mail_settings.mail_subject,
            "Message from Alice at 1700000000000",
        )
        self.assertEqual(settings.mail_from, "signal+{senderId}@example.com")

    def test_retry_tracks_signal_and_email_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(
                signal_number="+123",
                send_mail=True,
                transcription_enabled=True,
                mail_from="from@example.com",
                recipients="to@example.com",
                smtp_server="smtp.example.com",
                state_file=str(Path(directory) / "jobs.json"),
                spool_dir=str(Path(directory) / "spool"),
                cleanup=False,
            )
            jobs = JobStore(settings.state_file)
            email = FakeEmail()
            daemon = SignalMessageFilterDaemon(
                settings, nextcloud=None, jobs=jobs, email_sender=email
            )
            daemon.signal_client = FakeSignalClient()
            job = {
                "target": {"recipient": "+456"},
                "conversation": "+456",
                "sender": "+456",
                "senderName": "Alice",
                "timestamp": 1700000000000,
                "timestampText": "2023-11-14",
                "quoteTimestamp": 1700000000000,
                "quoteAuthor": "+456",
                "index": 1,
                "count": 1,
                "signalSent": False,
                "emailSent": False,
            }
            jobs.put("job", job)

            daemon._deliver_transcript("job", job, "Hello")
            self.assertTrue(job["signalSent"])
            self.assertTrue(job["emailSent"])
            self.assertTrue(job["completed"])
            self.assertEqual(len(daemon.signal_client.sent), 1)
            self.assertEqual(len(email.calls), 1)

            daemon._deliver_transcript("job", job, "Hello")
            self.assertEqual(len(daemon.signal_client.sent), 1)
            self.assertEqual(len(email.calls), 1)

    def test_transcript_email_templates_use_original_message_metadata(self):
        settings = Settings(
            signal_number="+123",
            mail_from="{senderName} <bot@example.com>",
            transcript_email_subject="Sprachnachricht von {senderName} ({senderId})",
            transcript_body_heading="Gruppe {groupName} ({groupId}), {timestampRaw}",
            transcript_quote_heading="Antwort an {quotedAuthorName} ({quotedAuthorId}), "
                                   "{quotedMessageId}; Bot {replyAuthorId}/{receiverId}",
            transcript_mail_signature="Transkription von {senderName} ({senderId})",
        )
        email = FakeEmail()
        daemon = SignalMessageFilterDaemon(settings, email_sender=email)
        daemon.signal_client = FakeSignalClient()
        job = {
            "target": {"group_id": "group"},
            "conversation": "group",
            "groupId": "group",
            "groupName": "Friends",
            "sender": "+456",
            "senderName": "Alice",
            "timestamp": 1700000000000,
            "timestampText": "2023-11-14",
            "quoteTimestamp": 1700000000000,
            "quoteAuthor": "+456",
            "index": 1,
            "count": 1,
            "signalSent": False,
            "emailSent": False,
        }
        daemon._deliver_transcript("job", job, "Hallo")

        args, kwargs = email.calls[0]
        self.assertEqual(args[0].mail_from, "Alice <bot@example.com>")
        self.assertEqual(kwargs["subject"], "Sprachnachricht von Alice (+456)")
        self.assertEqual(
            args[1],
            "Gruppe Friends (group), 1700000000000\n\n"
            "Antwort an Alice (+456), 1700000000000; Bot +123/+123\n\n"
            "Transcript:\nHallo\n\n-- \nTranskription von Alice (+456)",
        )
        self.assertEqual(daemon.signal_client.sent[0]["quote_author"], "+456")

        # Existing pending jobs lack groupName; they must remain deliverable.
        del job["groupName"]
        replacements = daemon._transcript_replacements(job)
        self.assertEqual(replacements["{groupName}"], "")

    def test_signal_reply_template_expands_original_message_metadata(self):
        settings = Settings(
            signal_number="+123",
            send_mail=False,
            reply_template="Transcript{part} from {senderName} ({senderId}) "
                           "at {timestamp}:\n{transcript}",
        )
        daemon = SignalMessageFilterDaemon(settings)
        daemon.signal_client = FakeSignalClient()
        job = {
            "target": {"group_id": "group"},
            "sender": "+456",
            "senderName": "Alice",
            "timestampText": "2023-11-14",
            "quoteTimestamp": 1700000000000,
            "quoteAuthor": "+456",
            "index": 2,
            "count": 3,
            "signalSent": False,
            "emailSent": False,
        }
        daemon._deliver_transcript("job", job, "Hallo {senderName}")
        self.assertEqual(
            daemon.signal_client.sent[0]["message"],
            "Transcript (2/3) from Alice (+456) at 2023-11-14:\nHallo {senderName}",
        )
        self.assertEqual(daemon.signal_client.sent[0]["quote_author"], "+456")

    def test_transcript_heading_is_configurable_or_empty(self):
        job = {
            "sender": "+456", "senderName": "Alice",
            "conversation": "+456", "timestamp": 1700000000000,
            "timestampText": "2023-11-14", "quoteAuthor": "+456",
            "quoteTimestamp": 1700000000000,
        }
        for heading, expected in (
            ("Transkription von {senderName}:", "Transkription von Alice:\nHallo"),
            ("", "Hallo"),
        ):
            with self.subTest(heading=heading):
                settings = Settings(
                    signal_number="+123", transcript_body_heading="",
                    transcript_quote_heading="", transcript_text_heading=heading,
                )
                daemon = SignalMessageFilterDaemon(settings)
                self.assertEqual(
                    daemon._render_transcript_email(
                        job, "Hallo", daemon._transcript_replacements(job)
                    ),
                    expected,
                )

    def test_group_name_is_persisted_with_voice_job(self):
        with tempfile.TemporaryDirectory() as directory:
            attachments = Path(directory) / "attachments"
            attachments.mkdir()
            (attachments / "voice").write_bytes(b"audio")
            settings = Settings(
                signal_number="+123",
                signal_data_path=directory,
                send_mail=False,
                transcription_enabled=True,
                spool_dir=str(Path(directory) / "spool"),
                state_file=str(Path(directory) / "jobs.json"),
                time_format="%Y/%m/%d %H:%M",
                reply_template="At {timestamp}: {transcript}",
            )
            jobs = JobStore(settings.state_file)
            daemon = SignalMessageFilterDaemon(settings, jobs=jobs)
            with patch.object(daemon, "_upload"), \
                    patch("signal_message_filter.daemon.local_timezone",
                          return_value=datetime.timezone.utc):
                daemon.handle_event({
                    "account": "+123",
                    "envelope": {
                        "sourceNumber": "+456",
                        "sourceName": "Alice",
                        "dataMessage": {
                            "timestamp": 1700000000000,
                            "groupInfo": {"groupId": "group", "groupName": "Friends"},
                            "attachments": [{
                                "id": "voice", "contentType": "audio/ogg",
                                "isVoiceNote": True,
                            }],
                        },
                    },
                })
            restored = JobStore(settings.state_file)
            self.assertEqual(restored.jobs["1700000000000-voice"]["groupName"], "Friends")
            self.assertIsNone(restored.jobs["1700000000000-voice"]["originalMessageId"])
            daemon.signal_client = FakeSignalClient()
            daemon._deliver_transcript(
                "1700000000000-voice", restored.jobs["1700000000000-voice"], "Hello"
            )
            self.assertEqual(daemon.signal_client.sent[0]["message"],
                             "At 2023/11/14 22:13: Hello")

    def test_transcripts_reference_original_email_after_restart(self):
        class FakeSMTP:
            messages = []

            def __init__(self, *args, **kwargs):
                pass

            def starttls(self):
                pass

            def sendmail(self, sender, recipients, text):
                self.messages.append(Parser(policy=policy.default).parsestr(text))

            def quit(self):
                pass

        for configured_id in (None, "<configured-unique@example.com>"):
            with self.subTest(configured_id=configured_id), tempfile.TemporaryDirectory() as directory:
                FakeSMTP.messages = []
                attachments = Path(directory) / "attachments"
                attachments.mkdir()
                for name in ("voice1", "voice2"):
                    (attachments / name).write_bytes(b"audio")
                settings = Settings(
                    signal_number="+123", signal_data_path=directory,
                    send_mail=True, transcription_enabled=True,
                    mail_from="bot@example.com", recipients="user@example.com",
                    smtp_server="smtp.example.com",
                    headers=(
                        ("X-Signal-Forwarded-For", "{receiverId}"),
                        ("X-Signal-Sender", "{senderName} ({senderId})"),
                    ) + ((("message-id", configured_id),) if configured_id else ()),
                    spool_dir=str(Path(directory) / "spool"),
                    state_file=str(Path(directory) / "jobs.json"),
                )
                daemon = SignalMessageFilterDaemon(
                    settings, jobs=JobStore(settings.state_file)
                )
                event = {
                    "account": "+123",
                    "envelope": {
                        "sourceNumber": "+456", "sourceName": "Alice",
                        "dataMessage": {
                            "timestamp": 1700000000000,
                            "attachments": [
                                {"id": name, "contentType": "audio/ogg", "isVoiceNote": True}
                                for name in ("voice1", "voice2")
                            ],
                        },
                    },
                }
                with patch("signal_message_filter.email.smtplib.SMTP", FakeSMTP), \
                        patch("socket.getfqdn", return_value="long-hostname-for-testing.example.com"):
                    with patch.object(daemon, "_upload"):
                        daemon.handle_event(event)
                    original = FakeSMTP.messages[0]
                    original_id = str(original["Message-ID"]).strip()
                    self.assertTrue(original_id.startswith("<"))
                    self.assertTrue(original_id.endswith(">"))
                    if configured_id:
                        self.assertEqual(original_id, configured_id)
                    self.assertEqual(len(original.get_all("Message-ID")), 1)
                    self.assertEqual(original["X-Signal-Forwarded-For"], "+123")
                    self.assertEqual(original["X-Signal-Sender"], "Alice (+456)")

                    jobs = JobStore(settings.state_file)
                    daemon = SignalMessageFilterDaemon(settings, jobs=jobs)
                    daemon.signal_client = FakeSignalClient()
                    transcript_ids = set()
                    for key, job in jobs.items():
                        self.assertEqual(job["originalMessageId"], original_id)
                        self.assertTrue(job["originalEmailSent"])
                        transcript_ids.add(job["transcriptMessageId"])
                        daemon._deliver_transcript(key, job, "Hallo")

                self.assertEqual(len(transcript_ids), 2)
                self.assertNotIn(original_id, transcript_ids)
                self.assertEqual(len(FakeSMTP.messages), 3)
                for message in FakeSMTP.messages[1:]:
                    self.assertEqual(str(message["In-Reply-To"]).strip(), original_id)
                    self.assertEqual(str(message["References"]).strip(), original_id)
                    self.assertIn(str(message["Message-ID"]).strip(), transcript_ids)
                    self.assertEqual(message["X-Signal-Forwarded-For"], "+123")
                    self.assertEqual(message["X-Signal-Sender"], "Alice (+456)")

    def test_transcript_configured_headers_do_not_override_threading(self):
        email = FakeEmail()
        daemon = SignalMessageFilterDaemon(
            Settings(signal_number="+123", headers=(
                ("message-id", "<configured@example.com>"),
                ("in-reply-to", "<other@example.com>"),
                ("REFERENCES", "<other@example.com>"),
                ("X-Quote", "{quotedAuthorName}:{quotedMessageId}"),
                ("X-Empty", ""),
            )),
            email_sender=email,
        )
        daemon.signal_client = FakeSignalClient()
        job = {
            "target": {"recipient": "+456"}, "conversation": "+456",
            "sender": "+456", "senderName": "Alice",
            "timestamp": 1700000000000, "timestampText": "2023-11-14",
            "quoteTimestamp": 1700000000000, "quoteAuthor": "+456",
            "index": 1, "count": 1, "signalSent": False, "emailSent": False,
            "originalMessageId": "<original@example.com>",
            "originalReferences": "<root@example.com>",
            "transcriptMessageId": "<transcript@example.com>",
        }
        daemon._deliver_transcript("job", job, "Hallo")
        self.assertEqual(email.calls[0][1]["headers"], {
            "X-Quote": "Alice:1700000000000",
            "Message-ID": "<transcript@example.com>",
            "In-Reply-To": "<original@example.com>",
            "References": "<root@example.com> <original@example.com>",
        })

        del job["originalMessageId"]
        del job["transcriptMessageId"]
        job["emailSent"] = False
        daemon._deliver_transcript("old-job", job, "Hallo")
        self.assertEqual(email.calls[1][1]["headers"], {
            "X-Quote": "Alice:1700000000000",
        })

    def test_older_transcription_jobs_do_not_invent_parent(self):
        email = FakeEmail()
        daemon = SignalMessageFilterDaemon(Settings(signal_number="+123"), email_sender=email)
        daemon.signal_client = FakeSignalClient()
        job = {
            "target": {"recipient": "+456"}, "conversation": "+456",
            "sender": "+456", "senderName": "Alice",
            "timestamp": 1700000000000, "timestampText": "2023-11-14",
            "quoteTimestamp": 1700000000000, "quoteAuthor": "+456",
            "index": 1, "count": 1, "signalSent": False, "emailSent": False,
        }
        daemon._deliver_transcript("job", job, "Hallo")
        self.assertNotIn("In-Reply-To", email.calls[0][1]["headers"])
        self.assertNotIn("References", email.calls[0][1]["headers"])

    def test_transcript_retry_preserves_thread_and_message_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "jobs.json")
            jobs = JobStore(path)
            job = {
                "target": {"recipient": "+456"}, "conversation": "+456",
                "sender": "+456", "senderName": "Alice",
                "timestamp": 1700000000000, "timestampText": "2023-11-14",
                "quoteTimestamp": 1700000000000, "quoteAuthor": "+456",
                "index": 1, "count": 1, "signalSent": True, "emailSent": False,
                "originalMessageId": "<original@example.com>",
                "transcriptMessageId": "<transcript@example.com>",
            }
            jobs.put("job", job)
            email = FakeEmail()
            daemon = SignalMessageFilterDaemon(
                Settings(signal_number="+123"), jobs=jobs, email_sender=email
            )
            with patch.object(daemon, "email_sender", side_effect=OSError("SMTP failed")):
                daemon._deliver_transcript("job", job, "Hallo")

            restored = JobStore(path)
            self.assertFalse(restored.jobs["job"]["emailSent"])
            daemon.jobs = restored
            daemon._deliver_transcript("job", restored.jobs["job"], "Hallo")
            self.assertEqual(email.calls[0][1]["headers"], {
                "Message-ID": "<transcript@example.com>",
                "In-Reply-To": "<original@example.com>",
                "References": "<original@example.com>",
            })

if __name__ == "__main__":
    unittest.main()
