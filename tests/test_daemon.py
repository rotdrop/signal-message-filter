import tempfile
import unittest
from pathlib import Path

from signal_message_filter.config import Settings
from signal_message_filter.daemon import SignalMessageFilterDaemon
from signal_message_filter.jobs import JobStore


class FakeSignalClient:
    def __init__(self):
        self.sent = []

    def send_message(self, **kwargs):
        self.sent.append(kwargs)


class FakeEmail:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))


class DaemonDeliveryTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
