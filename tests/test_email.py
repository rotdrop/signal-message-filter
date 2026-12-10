import shutil
import smtplib
import subprocess
import tempfile
import unittest
from dataclasses import replace
from email import policy
from email.parser import Parser, BytesParser
from pathlib import Path
from unittest.mock import patch

from signal_message_filter.cli import main
from signal_message_filter.config import Settings
from signal_message_filter.email import send_email
from signal_message_filter.gpg import EncryptionError, encrypt_message


class FakeSMTP:
    def __init__(self, messages, failures=()):
        self.messages = messages
        self.failures = failures
        self.closed = False

    def starttls(self):
        pass

    def sendmail(self, sender, recipients, text):
        if recipients[0] in self.failures:
            raise smtplib.SMTPRecipientsRefused({recipients[0]: (450, b"Try again")})
        self.messages.append((recipients, Parser(policy=policy.default).parsestr(text)))
        return {}

    def quit(self):
        self.closed = True

    def close(self):
        self.closed = True


class EmailTests(unittest.TestCase):
    def setUp(self):
        self.messages = []
        self.settings = Settings(
            signal_number="+123", mail_from="bot@example.com",
            mail_subject="Sensitive subject", recipients="alice@example.com, bob@example.com",
            smtp_server="smtp.example.com", encrypt_mail=True,
            gpg_keys=(("alice@example.com", "alice.asc"), ("bob@example.com", "bob.asc")),
        )

    def smtp(self, *args, **kwargs):
        return FakeSMTP(self.messages)

    def test_disabled_encryption_preserves_plain_delivery(self):
        with patch("signal_message_filter.email.encrypt_message") as encrypt:
            send_email(replace(self.settings, encrypt_mail=False), "Plain body",
                       headers={"Message-ID": "<root@example.com>"}, smtp_factory=self.smtp)
        encrypt.assert_not_called()
        recipients, message = self.messages[0]
        self.assertEqual(recipients, ["alice@example.com", "bob@example.com"])
        self.assertEqual(message["Message-ID"], "<root@example.com>")
        self.assertEqual(message.get_content().strip(), "Plain body")

    def test_missing_and_broken_keys_receive_content_free_notifications(self):
        with tempfile.TemporaryDirectory() as directory:
            attachment = Path(directory) / "private-filename.txt"
            attachment.write_text("Private attachment")
            with patch("signal_message_filter.email.encrypt_message",
                       side_effect=[b"-----BEGIN PGP MESSAGE-----\nsecret\n",
                                    EncryptionError("The public key is unusable.")]):
                deliveries = send_email(
                    self.settings, "Private body", [str(attachment)],
                    headers={
                        "Message-ID": "<sensitive@example.com>",
                        "References": "<private@example.com>", "X-Signal-Sender": "Private sender",
                    }, smtp_factory=self.smtp,
                )
        self.assertEqual(deliveries, {
            "alice@example.com": "encrypted", "bob@example.com": "notification",
        })
        encrypted = self.messages[0][1]
        self.assertEqual(encrypted["To"], "alice@example.com")
        self.assertEqual(encrypted.get_content_type(), "multipart/encrypted")
        self.assertEqual(encrypted.get_param("protocol"), "application/pgp-encrypted")
        self.assertEqual(encrypted["Message-ID"], "<sensitive@example.com>")
        notification = self.messages[1][1]
        self.assertEqual(notification["To"], "bob@example.com")
        self.assertEqual(notification["Subject"], "Email encryption could not be completed")
        self.assertIn("public key is unusable", notification.get_content())
        for secret in ("Private body", "Private attachment", "private-filename",
                       "Sensitive subject", "Private sender", "sensitive@example.com",
                       "private@example.com", "alice@example.com"):
            self.assertNotIn(secret, notification.as_string())
        self.assertEqual(notification.get_content_type(), "text/plain")
        self.assertIsNone(notification["Message-ID"])
        self.assertIsNone(notification["References"])

        self.messages.clear()
        send_email(replace(self.settings, gpg_keys=()), "Private body", smtp_factory=self.smtp)
        self.assertEqual(len(self.messages), 2)
        self.assertTrue(all("No public key is configured" in mail.get_content()
                            for _, mail in self.messages))

    def test_delivery_continues_after_smtp_failure_and_reports_success_immediately(self):
        progress = {}

        def smtp(*args, **kwargs):
            return FakeSMTP(self.messages, failures={"alice@example.com"})

        with patch("signal_message_filter.email.encrypt_message",
                   return_value=b"-----BEGIN PGP MESSAGE-----\nsecret\n"):
            with self.assertRaisesRegex(smtplib.SMTPException, "alice@example.com"):
                send_email(
                    self.settings, "Body", smtp_factory=smtp,
                    on_delivery=lambda address, outcome: progress.update({address: outcome}),
                )
            self.assertEqual(progress, {"bob@example.com": "encrypted"})
            self.assertEqual(len(self.messages), 1)
            send_email(self.settings, "Body", delivered_recipients=progress,
                       smtp_factory=self.smtp)
        self.assertEqual([recipients for recipients, _ in self.messages],
                         [["bob@example.com"], ["alice@example.com"]])

    def test_recipient_matching_handles_display_names_and_duplicates(self):
        with patch("signal_message_filter.email.encrypt_message",
                   return_value=b"-----BEGIN PGP MESSAGE-----\nsecret\n") as encrypt:
            send_email(
                replace(self.settings, recipients="Alice <ALICE@example.com>, alice@example.com"),
                "Body", smtp_factory=self.smtp,
            )
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(encrypt.call_args.args[1], "alice.asc")

    def test_smtp_quit_failure_does_not_repeat_accepted_delivery(self):
        servers = []
        progress = {}

        class DisconnectingSMTP(FakeSMTP):
            def quit(self):
                raise smtplib.SMTPServerDisconnected("Disconnected after acceptance")

        def smtp(*args, **kwargs):
            server = DisconnectingSMTP(self.messages)
            servers.append(server)
            return server

        send_email(
            replace(self.settings, gpg_keys=()), "Private body", smtp_factory=smtp,
            on_delivery=lambda address, outcome: progress.update({address: outcome}),
        )
        self.assertEqual(len(progress), 2)
        self.assertTrue(all(server.closed for server in servers))
        send_email(self.settings, "Private body", smtp_factory=self.smtp,
                   delivered_recipients=progress)
        self.assertEqual(len(self.messages), 2)

    def test_test_email_reports_notifications(self):
        with patch("signal_message_filter.cli.load_settings", return_value=self.settings), \
                patch("signal_message_filter.email.smtplib.SMTP", self.smtp), \
                patch("signal_message_filter.email.encrypt_message",
                      side_effect=EncryptionError("Invalid public key.")), \
                patch("builtins.print") as output:
            self.assertEqual(main(["--test-email"]), 0)
        output.assert_called_once_with(
            "Test email: 0 encrypted, 2 encryption-failure notifications sent"
        )

    def test_gpg_unavailable_and_timeout_are_explicit_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "key.asc"
            key.write_bytes(b"public key")
            for failure, expected in (
                (FileNotFoundError(), "not installed"),
                (subprocess.TimeoutExpired("gpg", 30), "could not complete"),
            ):
                with self.subTest(failure=failure), \
                        patch("signal_message_filter.gpg.subprocess.run", side_effect=failure):
                    with self.assertRaisesRegex(EncryptionError, expected):
                        encrypt_message(b"body", str(key))


@unittest.skipUnless(shutil.which("gpg"), "GnuPG is required for encryption integration tests")
class GpgIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="signal-message-filter-test-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.home = Path(cls.temporary.name) / "gnupg"
        cls.home.mkdir(mode=0o700)
        cls.addClassCleanup(
            subprocess.run, ["gpgconf", "--homedir", str(cls.home), "--kill", "gpg-agent"],
            capture_output=True, check=False,
        )
        cls.keys = {}
        for name, usage, extra in (
            ("alice", "encr", []), ("bob", "encr", []),
            ("expired", "encr", ["--faked-system-time", "20200101T000000"]),
            ("signing", "sign", []), ("revoked", "encr", []),
        ):
            cls.run_gpg(
                *extra, "--pinentry-mode", "loopback", "--passphrase", "",
                "--quick-generate-key", name + "@example.com", "rsa2048", usage, "1d",
            )
            key = Path(cls.temporary.name) / (name + ".asc")
            key.write_bytes(cls.run_gpg("--armor", "--export", name + "@example.com"))
            cls.keys[name] = str(key)

        listing = cls.run_gpg("--with-colons", "--list-keys", "revoked@example.com").decode()
        fingerprint = next(line.split(":")[9] for line in listing.splitlines()
                           if line.startswith("fpr:"))
        certificate = (cls.home / "openpgp-revocs.d" / (fingerprint + ".rev")).read_text()
        cls.run_gpg("--import", data=certificate.split("\n:")[1].encode())
        Path(cls.keys["revoked"]).write_bytes(cls.run_gpg("--armor", "--export", fingerprint))
        listing = cls.run_gpg("--with-colons", "--list-keys", "signing@example.com").decode()
        fingerprint = next(line.split(":")[9] for line in listing.splitlines()
                           if line.startswith("fpr:"))
        cls.run_gpg(
            "--pinentry-mode", "loopback", "--passphrase", "",
            "--quick-add-key", fingerprint, "rsa2048", "encr", "1d",
        )
        binary = Path(cls.temporary.name) / "subkey.gpg"
        binary.write_bytes(cls.run_gpg("--export", fingerprint))
        cls.keys["subkey"] = str(binary)

    @classmethod
    def run_gpg(cls, *args, data=None, check=True):
        result = subprocess.run(
            ["gpg", "--no-options", "--homedir", str(cls.home), "--batch", "--no-tty", *args],
            input=data, capture_output=True, timeout=30,
        )
        if check and result.returncode:
            raise AssertionError(result.stderr.decode())
        return result.stdout if check else result

    def test_each_recipient_decrypts_body_and_attachment_with_own_key(self):
        messages = []
        settings = Settings(
            signal_number="+123", mail_from="bot@example.com", encrypt_mail=True,
            recipients="alice@example.com,bob@example.com", smtp_server="smtp.example.com",
            gpg_keys=tuple((name + "@example.com", self.keys[name]) for name in ("alice", "bob")),
        )
        attachment = Path(self.temporary.name) / "private.bin"
        attachment.write_bytes(b"\x00\xffprivate attachment")
        deliveries = send_email(
            settings, "Private body with UTF-8: Gr\u00fc\u00dfe", [str(attachment)],
            headers={"Message-ID": "<root@example.com>", "In-Reply-To": "<parent@example.com>"},
            smtp_factory=lambda *args, **kwargs: FakeSMTP(messages),
        )
        self.assertEqual(set(deliveries.values()), {"encrypted"})
        for recipients, message in messages:
            self.assertEqual(message["To"], recipients[0])
            self.assertEqual(message["Message-ID"], "<root@example.com>")
            self.assertEqual(message["In-Reply-To"], "<parent@example.com>")
            self.assertEqual(message.get_param("protocol"), "application/pgp-encrypted")
            version, payload = list(message.iter_parts())
            self.assertEqual(version.get_content_type(), "application/pgp-encrypted")
            self.assertEqual(version.get_payload().strip(), "Version: 1")
            self.assertNotIn("Private body", message.as_string())
            self.assertNotIn("private.bin", message.as_string())
            ciphertext = payload.get_payload(decode=True)
            name = recipients[0].split("@")[0]
            decrypted = self.run_gpg(
                "--try-secret-key", name + "@example.com", "--skip-hidden-recipients",
                "--decrypt", data=ciphertext,
            )
            content = BytesParser(policy=policy.default).parsebytes(decrypted)
            self.assertEqual(content.get_body().get_content().strip(),
                             "Private body with UTF-8: Gr\u00fc\u00dfe")
            attached = list(content.iter_attachments())
            self.assertEqual(attached[0].get_filename(), "private.bin")
            self.assertEqual(attached[0].get_payload(decode=True), b"\x00\xffprivate attachment")
            # Inspect the encrypted session-key packet, not just decrypt with a shared keyring.
            packets = self.run_gpg("--list-packets", data=ciphertext).decode()
            listing = self.run_gpg("--with-colons", "--list-keys", name + "@example.com").decode()
            key_id = next(line.split(":")[4] for line in listing.splitlines()
                          if line.startswith("pub:"))
            self.assertIn("keyid " + key_id, packets)
            self.assertEqual(packets.count(":pubkey enc packet:"), 1)

    def test_unusable_keys_do_not_encrypt(self):
        invalid = Path(self.temporary.name) / "invalid.asc"
        invalid.write_text("not a key")
        multiple = Path(self.temporary.name) / "multiple.asc"
        multiple.write_bytes(self.run_gpg("--armor", "--export",
                                         "alice@example.com", "bob@example.com"))
        for key in (self.keys["expired"], self.keys["signing"], self.keys["revoked"],
                    str(invalid), str(multiple), str(invalid) + ".missing"):
            with self.subTest(key=key), self.assertRaises(EncryptionError):
                encrypt_message(b"Private body", key)

    def test_binary_export_with_encryption_subkey_is_supported(self):
        ciphertext = encrypt_message(b"Private body", self.keys["subkey"])
        self.assertEqual(self.run_gpg("--decrypt", data=ciphertext), b"Private body")


if __name__ == "__main__":
    unittest.main()
