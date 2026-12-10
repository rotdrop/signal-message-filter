import os
import tempfile
import unittest
from pathlib import Path

from signal_message_filter.config import ConfigurationError, load_settings


class ConfigTests(unittest.TestCase):
    def test_optional_encryption_and_per_recipient_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.ini"
            basic = "[SIGNAL]\nsignalnumber = +123\n[SWITCHES]\nsendmail = False\n"
            path.write_text(basic)
            self.assertFalse(load_settings(path).encrypt_mail)
            path.write_text(
                basic + "[MAIL]\nencrypt = True\n[GPG_KEYS]\n"
                "Alice@example.com = ~/alice.asc\n"
                "bob@example.com = $HOME/bob.asc\n"
                "missing@example.com =\n",
            )
            settings = load_settings(path)
            self.assertTrue(settings.encrypt_mail)
            self.assertEqual(settings.gpg_keys, (
                ("alice@example.com", os.path.expanduser("~/alice.asc")),
                ("bob@example.com", os.path.expandvars("$HOME/bob.asc")),
                ("missing@example.com", ""),
            ))

    def test_transcript_heading_defaults_and_can_be_omitted(self):
        for option, expected in (("", "Transcript:"), ("transcriptheading =\n", "")):
            with self.subTest(option=option), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.ini"
                path.write_text(
                    "[SIGNAL]\nsignalnumber = +123\n"
                    "[SWITCHES]\nsendmail = False\n"
                    "[REPLY]\n" + option,
                    encoding="utf-8",
                )
                self.assertEqual(load_settings(path).transcript_text_heading, expected)

    def test_reply_template_decodes_unicode_without_corrupting_utf8(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.ini"
            path.write_text(
                "[SIGNAL]\nsignalnumber = +123\n"
                "[SWITCHES]\nsendmail = False\n"
                "[REPLY]\n"
                r"template = \U0001f399\ufe0f Grüße\\name\n{transcript}" "\n"
                "bodyheading = Nachricht von {senderName}\n"
                "quoteheading = Antwort an {quotedAuthorId}\n"
                "transcriptheading = Transkription von {senderName}:\n",
                encoding="utf-8",
            )
            settings = load_settings(path)
            self.assertEqual(settings.reply_template, "🎙️ Grüße\\name\n{transcript}")
            self.assertEqual(settings.transcript_body_heading, "Nachricht von {senderName}")
            self.assertEqual(settings.transcript_quote_heading, "Antwort an {quotedAuthorId}")
            self.assertEqual(settings.transcript_text_heading, "Transkription von {senderName}:")

    def test_invalid_unicode_escape_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.ini"
            path.write_text(
                "[SIGNAL]\nsignalnumber = +123\n"
                "[SWITCHES]\nsendmail = False\n"
                "[REPLY]\n" r"template = \U00110000" "\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigurationError, "invalid Unicode escape"):
                load_settings(path)

    def test_email_only_does_not_require_nextcloud(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.ini"
            path.write_text(
                "[SIGNAL]\n"
                "signalnumber = +123\n"
                "[SWITCHES]\n"
                "sendmail = True\n"
                "transcription = False\n"
                "[MAIL]\n"
                "mailfrom = from@example.com\n"
                "mailsubject = Signal\n"
                "mailsubjectvoice = Voice from {senderName}\n"
                "addr_list = to@example.com\n"
                "smtpserver = smtp.example.com\n",
                encoding="utf-8",
            )
            settings = load_settings(str(path))
            self.assertTrue(settings.send_mail)
            self.assertFalse(settings.transcription_enabled)
            self.assertEqual(settings.mail_subject_voice, "Voice from {senderName}")

    def test_transcription_only_does_not_require_mail(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.ini"
            path.write_text(
                "[SIGNAL]\n"
                "signalnumber = +123\n"
                "[SWITCHES]\n"
                "sendmail = False\n"
                "transcription = True\n"
                "[NEXTCLOUD]\n"
                "url = https://nextcloud.example\n"
                "user = alice\n"
                "password = secret\n",
                encoding="utf-8",
            )
            settings = load_settings(str(path))
            self.assertFalse(settings.send_mail)
            self.assertTrue(settings.transcription_enabled)


if __name__ == "__main__":
    unittest.main()
