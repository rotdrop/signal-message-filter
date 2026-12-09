import os
import tempfile
import unittest
from pathlib import Path

from signal_message_filter.config import ConfigurationError, load_settings


class ConfigTests(unittest.TestCase):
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
