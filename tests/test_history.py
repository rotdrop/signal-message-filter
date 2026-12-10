import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from email import policy
from email.parser import Parser
from pathlib import Path
from unittest.mock import patch

from signal_message_filter.config import ConfigurationError, Settings, load_settings
from signal_message_filter.daemon import SignalMessageFilterDaemon
from signal_message_filter.history import MessageHistory
from signal_message_filter.jobs import JobStore
from signal_message_filter.jsonrpc_client import SignalRpcError


def received(timestamp, number="+456", uuid="alice-uuid", quote=None, group=None):
    data = {"timestamp": timestamp, "message": "Hello"}
    if quote:
        data["quote"] = quote
    if group:
        data["groupInfo"] = {"groupId": group}
    return {
        "account": "+123",
        "envelope": {"sourceNumber": number, "sourceUuid": uuid, "dataMessage": data},
    }


def sent(timestamp, quote=None, group=None):
    data = {
        "timestamp": timestamp, "message": "Reply",
        "destinationNumber": "+456", "destinationUuid": "alice-uuid",
    }
    if quote:
        data["quote"] = quote
    if group:
        data["groupInfo"] = {"groupId": group}
    return {
        "account": "+123",
        "envelope": {
            "sourceNumber": "+123", "sourceUuid": "own-uuid",
            "syncMessage": {"sentMessage": data},
        },
    }


class HistoryTests(unittest.TestCase):
    def test_replies_to_sent_transcripts_thread_after_restart(self):
        for conversation in ("direct", "group", "note-to-self"):
            with self.subTest(conversation=conversation), tempfile.TemporaryDirectory() as directory:
                attachments = Path(directory) / "attachments"
                attachments.mkdir()
                (attachments / "voice").write_bytes(b"audio")
                settings = Settings(
                    signal_number="+123", signal_data_path=directory,
                    transcription_enabled=True, include_own=False,
                    spool_dir=str(Path(directory) / "spool"),
                    state_file=str(Path(directory) / "jobs.json"),
                )
                original = received(100, group="group-a" if conversation == "group" else None)
                if conversation == "note-to-self":
                    settings = replace(settings, include_own=True)
                    original = sent(100)
                    original["envelope"]["syncMessage"]["sentMessage"].update({
                        "destinationNumber": "+123", "destinationUuid": "own-uuid",
                    })
                data = original["envelope"].get("dataMessage") or \
                    original["envelope"]["syncMessage"]["sentMessage"]
                data["attachments"] = [
                    {"id": "voice", "contentType": "audio/ogg", "isVoiceNote": True},
                ]
                messages = []
                history_path = str(Path(directory) / "history.sqlite3")
                history = MessageHistory(history_path)
                daemon = SignalMessageFilterDaemon(
                    settings, history=history, jobs=JobStore(settings.state_file),
                    email_sender=lambda *args, **kwargs: messages.append(kwargs["headers"]),
                )
                with patch.object(daemon, "_upload"):
                    daemon.handle_event(original)
                original_id = messages[-1]["Message-ID"]
                daemon.signal_client = unittest.mock.Mock()
                daemon.signal_client.list_contacts.return_value = []
                daemon.signal_client.send_message.return_value = 200
                daemon.signal_client.account_identifiers.return_value = {"+123", "own-uuid"}
                job = daemon.jobs.jobs["100-voice"]
                daemon._deliver_transcript("100-voice", job, "Hello world")
                transcript_id = messages[-1]["Message-ID"]
                self.assertEqual(messages[-1]["In-Reply-To"], original_id)
                self.assertNotEqual(transcript_id, original_id)
                # Retrying delivery must not create ambiguous duplicate history entries.
                daemon._deliver_transcript("100-voice", job, "Hello world")
                daemon.signal_client.send_message.assert_called_once()
                history.close()

                history = MessageHistory(history_path)
                self.addCleanup(history.close)
                daemon = SignalMessageFilterDaemon(
                    settings, history=history,
                    email_sender=lambda *args, **kwargs: messages.append(kwargs["headers"]),
                )
                reply = received(
                    300, quote={"id": 200, "authorUuid": "own-uuid", "text": "Hello world"},
                    group="group-a" if conversation == "group" else None,
                )
                if conversation == "note-to-self":
                    reply = sent(300, quote={
                        "id": 200, "authorUuid": "own-uuid", "text": "Hello world",
                    })
                    reply["envelope"]["syncMessage"]["sentMessage"].update({
                        "destinationNumber": "+123", "destinationUuid": "own-uuid",
                    })
                daemon.handle_event(reply)
                self.assertEqual(messages[-1]["In-Reply-To"], transcript_id)
                self.assertEqual(messages[-1]["References"], original_id + " " + transcript_id)

                data = reply["envelope"].get("dataMessage") or \
                    reply["envelope"]["syncMessage"]["sentMessage"]
                data["timestamp"] = 400
                data["quote"]["authorUuid"] = "unrelated-uuid"
                data["quote"]["authorNumber"] = "+123"
                daemon.handle_event(reply)
                self.assertNotIn("In-Reply-To", messages[-1])

    def test_transcript_history_retry_does_not_resend_delivered_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(signal_number="+123")
            jobs_path = str(Path(directory) / "jobs.json")
            history = MessageHistory(str(Path(directory) / "history.sqlite3"))
            self.addCleanup(history.close)
            job = {
                "target": {"recipient": "+456"}, "conversation": "+456",
                "conversations": ["direct:+456", "direct:alice-uuid"],
                "sender": "+456", "senderName": "Alice",
                "timestamp": 100, "timestampText": "original time",
                "quoteTimestamp": 100, "quoteAuthor": "+456",
                "index": 1, "count": 1,
                "transcriptMessageId": "<transcript@example.org>",
            }
            daemon = SignalMessageFilterDaemon(
                settings, history=history, jobs=JobStore(jobs_path),
                email_sender=unittest.mock.Mock(),
            )
            daemon.signal_client = unittest.mock.Mock()
            daemon.signal_client.send_message.return_value = 200
            daemon.signal_client.account_identifiers.side_effect = SignalRpcError("unavailable")
            daemon.jobs.put("job", job)
            with self.assertLogs("signal_message_filter.daemon", level="ERROR"):
                daemon._deliver_transcript("job", job, "Hello world")
            self.assertNotIn("completed", job)
            daemon.jobs = JobStore(jobs_path)
            daemon.signal_client.account_identifiers.side_effect = None
            daemon.signal_client.account_identifiers.return_value = {"+123", "own-uuid"}
            daemon._deliver_transcript("job", daemon.jobs.jobs["job"], "Hello world")
            daemon.signal_client.send_message.assert_called_once()
            daemon.email_sender.assert_called_once()
            self.assertEqual(
                history.find("+123", 200, {"direct:alice-uuid"}, {"own-uuid"})[:2],
                ("<transcript@example.org>", ""),
            )
            self.assertTrue(daemon.jobs.jobs["job"]["completed"])

    def test_quote_name_precedence_and_persistence_after_restart(self):
        cases = [
            ((("+456", "Override"),), [{"uuid": "alice-uuid", "name": "RPC"}],
             "Current", "Override"),
            ((), [{"uuid": "alice-uuid", "name": "RPC",
                   "profile": {"givenName": "Profile"}}], "Current", "RPC"),
            ((), [{"uuid": "alice-uuid", "profile": {
                "givenName": "Profile", "familyName": "Name",
            }}], "Current", "Profile Name"),
            ((), [], "Current", "Current"),
            ((), [], "", "Stored"),
        ]
        for contacts, rpc_names, current_name, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                path = str(Path(directory) / "history.sqlite3")
                history = MessageHistory(path)
                daemon = SignalMessageFilterDaemon(
                    Settings(signal_number="+123"), history=history,
                    email_sender=lambda *args, **kwargs: None,
                )
                original = received(100)
                original["envelope"]["sourceName"] = "Stored"
                daemon.handle_event(original)
                history.close()

                history = MessageHistory(path)
                self.addCleanup(history.close)
                messages = []
                daemon = SignalMessageFilterDaemon(
                    Settings(signal_number="+123", contacts=contacts,
                             quote_heading="{quotedAuthorName} wrote:"),
                    history=history,
                    email_sender=lambda settings, text, *args, **kwargs: messages.append(text),
                )
                daemon.signal_client = unittest.mock.Mock()
                daemon.signal_client.list_contacts.return_value = rpc_names
                reply = received(200, quote={
                    "id": 100, "authorUuid": "alice-uuid", "text": "Original",
                })
                reply["envelope"]["sourceName"] = current_name
                daemon.handle_event(reply)
                self.assertIn(expected + " wrote:\n> Original", messages[-1])

    def test_contact_cache_refresh_and_failure_preserve_forwarding(self):
        now = [1000]
        messages = []
        daemon = SignalMessageFilterDaemon(
            Settings(signal_number="+123", quote_heading="{quotedAuthorName} wrote:"),
            clock=lambda: now[0],
            email_sender=lambda settings, text, *args, **kwargs: messages.append(text),
        )
        daemon.signal_client = unittest.mock.Mock()
        daemon.signal_client.list_contacts.side_effect = [
            [{"uuid": "bob-uuid", "name": "Bob"}], SignalRpcError("unavailable"),
            [{"uuid": "bob-uuid", "name": "Robert"}],
        ]
        event = received(200, quote={"id": 100, "authorUuid": "bob-uuid", "text": "Original"})
        daemon.handle_event(event)
        daemon.handle_event(event)
        self.assertEqual(daemon.signal_client.list_contacts.call_count, 1)
        self.assertIn("Bob wrote:", messages[-1])
        now[0] += 300
        with self.assertLogs("signal_message_filter.daemon", level="WARNING"):
            daemon.handle_event(event)
        self.assertIn("Bob wrote:", messages[-1])
        now[0] += 300
        daemon.handle_event(event)
        self.assertIn("Robert wrote:", messages[-1])

    def test_stored_quote_names_are_scoped_and_contact_overrides_follow_rpc_aliases(self):
        cases = [
            ("stored group author", "group-a", "bob-uuid", 100, (), 1, "+123", "Stored Bob"),
            ("contact alias override", "group-a", "bob-uuid", 100,
             (("+789", "Override Bob"),), 1, "+123", "Override Bob"),
            ("other conversation", "group-b", "bob-uuid", 100, (), 1, "+123", "unknown"),
            ("other UUID", "group-a", "other-uuid", 100, (), 1, "+123", "unknown"),
            ("missing message", "group-a", "bob-uuid", 999, (), 1, "+123", "unknown"),
            ("ambiguous", "group-a", "bob-uuid", 100, (), 2, "+123", "unknown"),
            ("other account", "group-a", "bob-uuid", 100, (), 1, "+999", "unknown"),
        ]
        for label, group, uuid, timestamp, contacts, copies, account, expected in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                history = MessageHistory(str(Path(directory) / "history.sqlite3"))
                self.addCleanup(history.close)
                for _ in range(copies):
                    history.put(account, 100, {"group:group-a"}, {"+789", "bob-uuid"},
                                "<bob@example.org>", "", "Stored Bob")
                messages = []
                daemon = SignalMessageFilterDaemon(
                    Settings(signal_number="+123", contacts=contacts,
                             quote_heading="{quotedAuthorName} wrote:"),
                    history=history,
                    email_sender=lambda settings, text, *args, **kwargs: messages.append(text),
                )
                daemon.signal_client = unittest.mock.Mock()
                daemon.signal_client.list_contacts.return_value = (
                    [{"number": "+789", "uuid": "bob-uuid", "name": "RPC Bob"}]
                    if contacts else []
                )
                event = received(200, group=group, quote={
                    "id": timestamp, "authorUuid": uuid, "authorNumber": "+789",
                    "text": "Original",
                })
                event["envelope"]["sourceName"] = "Alice"
                daemon.handle_event(event)
                self.assertIn(expected + " wrote:\n> Original", messages[-1])

    def test_legacy_database_migration_preserves_threading(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "history.sqlite3")
            with sqlite3.connect(path) as connection:
                connection.executescript("""
                    CREATE TABLE messages (
                        id INTEGER PRIMARY KEY, account TEXT NOT NULL,
                        timestamp INTEGER NOT NULL, message_id TEXT NOT NULL,
                        references_header TEXT NOT NULL, created REAL NOT NULL
                    );
                    CREATE TABLE identities (
                        message INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                        kind TEXT NOT NULL, value TEXT NOT NULL,
                        PRIMARY KEY (message, kind, value)
                    );
                    INSERT INTO messages VALUES (1, '+123', 100, '<old@example.org>', '', 1);
                    INSERT INTO identities VALUES (1, 'conversation', 'direct:alice-uuid');
                    INSERT INTO identities VALUES (1, 'author', 'alice-uuid');
                """)
            history = MessageHistory(path)
            self.addCleanup(history.close)
            self.assertEqual(
                history.find("+123", 100, {"direct:alice-uuid"}, {"alice-uuid"}),
                ("<old@example.org>", "", ""),
            )
            history.put("+123", 200, {"direct:alice-uuid"}, {"alice-uuid"},
                        "<new@example.org>", "", "Alice")
            self.assertEqual(
                history.find("+123", 200, {"direct:alice-uuid"}, {"alice-uuid"})[2],
                "Alice",
            )

    def test_smtp_receives_thread_headers_for_plain_messages(self):
        messages = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def starttls(self):
                pass

            def sendmail(self, sender, recipients, text):
                messages.append(Parser(policy=policy.default).parsestr(text))

            def quit(self):
                pass

        with tempfile.TemporaryDirectory() as directory:
            history = MessageHistory(str(Path(directory) / "history.sqlite3"))
            self.addCleanup(history.close)
            settings = Settings(
                signal_number="+123", mail_from="bot@example.org",
                recipients="user@example.org", smtp_server="smtp.example.org",
            )
            daemon = SignalMessageFilterDaemon(settings, history=history)
            with patch("signal_message_filter.email.smtplib.SMTP", FakeSMTP):
                daemon.handle_event(received(100))
                daemon.handle_event(sent(200, {"id": 100, "authorUuid": "alice-uuid"}))
            root = str(messages[0]["Message-ID"])
            self.assertEqual(str(messages[1]["In-Reply-To"]), root)
            self.assertEqual(str(messages[1]["References"]), root)
            self.assertNotEqual(str(messages[1]["Message-ID"]), root)

    def test_thread_survives_restart_and_handles_aliases_and_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "history.sqlite3")
            messages = []
            settings = Settings(signal_number="+123")

            def send(*args, **kwargs):
                messages.append(kwargs["headers"].copy())

            history = MessageHistory(path)
            daemon = SignalMessageFilterDaemon(settings, history=history, email_sender=send)
            daemon.handle_event(received(100))
            root = messages[-1]["Message-ID"]
            history.close()

            history = MessageHistory(path)
            self.addCleanup(history.close)
            daemon = SignalMessageFilterDaemon(settings, history=history, email_sender=send)
            daemon.handle_event(sent(200, {"id": 100, "authorUuid": "alice-uuid"}))
            reply = messages[-1]["Message-ID"]
            self.assertEqual(messages[-1]["In-Reply-To"], root)
            self.assertEqual(messages[-1]["References"], root)
            daemon.handle_event(received(
                300, quote={"id": 200, "authorUuid": "own-uuid"}
            ))
            self.assertEqual(messages[-1]["In-Reply-To"], reply)
            self.assertEqual(messages[-1]["References"], root + " " + reply)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_missing_ambiguous_and_different_conversation_do_not_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            history = MessageHistory(str(Path(directory) / "history.sqlite3"))
            self.addCleanup(history.close)
            messages = []
            daemon = SignalMessageFilterDaemon(
                Settings(signal_number="+123"), history=history,
                email_sender=lambda *args, **kwargs: messages.append(kwargs["headers"].copy()),
            )
            daemon.handle_event(received(100, group="group-a"))
            for event in (
                received(101, quote={"id": 100, "authorUuid": "alice-uuid"}, group="group-b"),
                received(102, quote={"id": 100, "authorUuid": "unknown"}, group="group-a"),
                received(106, quote={"id": 100, "authorUuid": "unknown",
                                     "authorNumber": "+456"}, group="group-a"),
                received(103, quote={"id": 100, "authorUuid": "alice-uuid",
                                     "groupId": "group-b"}, group="group-a"),
                received(104, quote={"id": 999, "authorUuid": "alice-uuid"}, group="group-a"),
            ):
                daemon.handle_event(event)
                self.assertNotIn("In-Reply-To", messages[-1])
            daemon.handle_event(received(100, group="group-a"))
            daemon.handle_event(received(
                105, quote={"id": 100, "authorUuid": "alice-uuid"}, group="group-a"
            ))
            self.assertNotIn("In-Reply-To", messages[-1])

    def test_long_reference_chains_keep_root_and_recent_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            history = MessageHistory(str(Path(directory) / "history.sqlite3"))
            self.addCleanup(history.close)
            messages = []
            daemon = SignalMessageFilterDaemon(
                Settings(signal_number="+123"), history=history,
                email_sender=lambda *args, **kwargs: messages.append(kwargs["headers"].copy()),
            )
            daemon.handle_event(received(100))
            for timestamp in range(101, 123):
                daemon.handle_event(received(
                    timestamp, quote={"id": timestamp - 1, "authorUuid": "alice-uuid"}
                ))
            references = messages[-1]["References"].split()
            self.assertEqual(len(references), 20)
            self.assertEqual(references[0], messages[0]["Message-ID"])
            self.assertEqual(references[1:], [item["Message-ID"] for item in messages[3:-1]])

    def test_failed_email_is_not_added_to_history(self):
        with tempfile.TemporaryDirectory() as directory:
            history = MessageHistory(str(Path(directory) / "history.sqlite3"))
            self.addCleanup(history.close)
            daemon = SignalMessageFilterDaemon(
                Settings(signal_number="+123"), history=history,
                email_sender=lambda *args, **kwargs: None,
            )
            with patch.object(daemon, "email_sender", side_effect=OSError("SMTP failed")):
                with self.assertLogs("signal_message_filter.daemon", level="ERROR"):
                    daemon.handle_event(received(100))
            self.assertIsNone(history.find("+123", 100, {"direct:alice-uuid"}, {"alice-uuid"}))

    def test_database_errors_are_logged_without_preventing_forwarding(self):
        messages = []
        history = unittest.mock.Mock()
        history.find.side_effect = sqlite3.OperationalError("locked")
        history.put.side_effect = sqlite3.OperationalError("locked")
        daemon = SignalMessageFilterDaemon(
            Settings(signal_number="+123"), history=history,
            email_sender=lambda *args, **kwargs: messages.append(kwargs["headers"].copy()),
        )
        with self.assertLogs("signal_message_filter.daemon", level="ERROR") as logged:
            daemon.handle_event(received(200, quote={"id": 100, "authorUuid": "alice-uuid"}))
        self.assertEqual(len(logged.output), 2)
        self.assertEqual(len(messages), 1)
        self.assertNotIn("In-Reply-To", messages[0])

    def test_note_to_self_sync_with_uuid_only_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            history = MessageHistory(str(Path(directory) / "history.sqlite3"))
            self.addCleanup(history.close)
            messages = []
            daemon = SignalMessageFilterDaemon(
                Settings(signal_number="+123"), history=history,
                email_sender=lambda *args, **kwargs: messages.append(kwargs["headers"].copy()),
            )
            first = sent(100)
            first["envelope"]["syncMessage"]["sentMessage"].update({
                "destinationNumber": None, "destinationUuid": "own-uuid",
            })
            daemon.handle_event(first)
            reply = sent(200, {"id": 100, "authorUuid": "own-uuid"})
            reply["envelope"]["syncMessage"]["sentMessage"].update({
                "destinationNumber": None, "destinationUuid": "own-uuid",
            })
            daemon.handle_event(reply)
            self.assertEqual(messages[1]["In-Reply-To"], messages[0]["Message-ID"])

    def test_configured_headers_take_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            history = MessageHistory(str(Path(directory) / "history.sqlite3"))
            self.addCleanup(history.close)
            messages = []
            settings = Settings(signal_number="+123")
            daemon = SignalMessageFilterDaemon(
                settings, history=history,
                email_sender=lambda *args, **kwargs: messages.append(kwargs["headers"].copy()),
            )
            daemon.handle_event(received(100))
            daemon.settings = Settings(signal_number="+123", headers=(
                ("message-id", "<configured@example.org>"),
                ("in-reply-to", "<other@example.org>"),
                ("references", "<custom@example.org>"),
                ("X-Signal-Forwarded-For", "{receiverId}"),
            ))
            daemon.handle_event(sent(200, {"id": 100, "authorUuid": "alice-uuid"}))
            self.assertEqual(messages[-1], {
                "message-id": "<configured@example.org>",
                "in-reply-to": "<other@example.org>",
                "references": "<custom@example.org>",
                "X-Signal-Forwarded-For": "+123",
            })
            daemon.settings = Settings(signal_number="+123", headers=(
                ("in-reply-to", "<other@example.org>"),
            ))
            daemon.handle_event(sent(300, {"id": 100, "authorUuid": "alice-uuid"}))
            self.assertNotIn("References", messages[-1])

    def test_transcript_references_the_original_reply_chain_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "attachments").mkdir()
            (path / "attachments" / "voice").write_bytes(b"audio")
            history = MessageHistory(str(path / "history.sqlite3"))
            self.addCleanup(history.close)
            settings = Settings(
                signal_number="+123", signal_data_path=directory, transcription_enabled=True,
                state_file=str(path / "jobs.json"), spool_dir=str(path / "spool"),
            )
            messages = []
            jobs = JobStore(settings.state_file)
            daemon = SignalMessageFilterDaemon(
                settings, jobs=jobs, history=history,
                email_sender=lambda *args, **kwargs: messages.append(kwargs["headers"].copy()),
            )
            daemon.handle_event(received(100))
            root = messages[-1]["Message-ID"]
            event = received(200, quote={"id": 100, "authorUuid": "alice-uuid"})
            event["envelope"]["dataMessage"]["attachments"] = [{
                "id": "voice", "contentType": "audio/ogg", "isVoiceNote": True,
            }]
            with patch.object(daemon, "_upload"):
                daemon.handle_event(event)
            original = messages[-1]["Message-ID"]
            jobs = JobStore(settings.state_file)
            daemon.jobs = jobs
            daemon.signal_client = unittest.mock.Mock()
            key, job = jobs.items()[0]
            daemon._deliver_transcript(key, job, "Transcript")
            self.assertEqual(messages[-1]["In-Reply-To"], original)
            self.assertEqual(messages[-1]["References"], root + " " + original)

    def test_retention_and_account_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            now = [1000000]
            history = MessageHistory(
                str(Path(directory) / "history.sqlite3"), retention_days=1,
                clock=lambda: now[0],
            )
            self.addCleanup(history.close)
            history.put("+123", 100, {"direct:b"}, {"a"}, "<a@example.org>", "")
            self.assertIsNone(history.find("+999", 100, {"direct:b"}, {"a"}))
            self.assertIsNotNone(history.find("+123", 100, {"direct:b"}, {"a"}))
            now[0] += 86401
            self.assertIsNone(history.find("+123", 100, {"direct:b"}, {"a"}))
            self.assertEqual(history.connection.execute("SELECT COUNT(*) FROM identities").fetchone()[0], 0)

    def test_retention_config_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.ini"
            path.write_text(
                "[SIGNAL]\nsignalnumber = +123\n[SWITCHES]\nsendmail = False\n"
                "[STATE]\nhistoryretentiondays = -1\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigurationError, "historyretentiondays"):
                load_settings(path)


if __name__ == "__main__":
    unittest.main()
