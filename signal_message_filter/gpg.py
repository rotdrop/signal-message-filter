import subprocess
import tempfile

from .config import expand_path


class EncryptionError(Exception):
    pass


def encrypt_message(content, key_file):
    if not key_file:
        raise EncryptionError("No public key is configured for this address.")
    try:
        with open(expand_path(key_file), "rb") as stream:
            public_key = stream.read()
    except OSError as error:
        raise EncryptionError("The configured public key file cannot be read.") from error

    # Never use or modify the service user's personal keyring or GPG configuration.
    with tempfile.TemporaryDirectory(prefix="signal-message-filter-gpg-") as home:
        command = [
            "gpg", "--no-options", "--homedir", home, "--batch", "--no-tty",
            "--no-autostart", "--auto-key-locate", "clear", "--no-auto-key-retrieve",
        ]

        def run(*arguments, data=None):
            try:
                result = subprocess.run(
                    command + list(arguments), input=data, capture_output=True,
                    timeout=30, check=False,
                )
            except FileNotFoundError as error:
                raise EncryptionError("GnuPG is not installed on the forwarding service.") from error
            except (OSError, subprocess.TimeoutExpired) as error:
                raise EncryptionError("GnuPG could not complete encryption.") from error
            if result.returncode:
                raise EncryptionError("The configured public key is invalid or unusable for encryption.")
            return result.stdout

        run("--import-options", "import-minimal", "--import", data=public_key)
        listing = run("--with-colons", "--list-keys")
        fingerprints = []
        primary = False
        for line in listing.splitlines():
            fields = line.split(b":")
            if fields[0] == b"pub":
                primary = True
            elif fields[0] == b"sub":
                primary = False
            elif fields[0] == b"fpr" and primary:
                fingerprints.append(fields[9].decode("ascii"))
                primary = False
        if len(fingerprints) != 1:
            raise EncryptionError("The public key file must contain exactly one primary key.")
        ciphertext = run(
            "--trust-model", "always", "--armor", "--encrypt",
            "--recipient", fingerprints[0], data=content,
        )
        if not ciphertext.startswith(b"-----BEGIN PGP MESSAGE-----"):
            raise EncryptionError("GnuPG did not produce an encrypted message.")
        return ciphertext
