import argparse
import logging
import smtplib
import sqlite3
import sys

from . import __version__
from .config import (
    DEFAULT_CONFIG_FILE,
    ConfigurationError,
    apply_overrides,
    load_settings,
)
from .daemon import SignalMessageFilterDaemon
from .email import send_email
from .history import MessageHistory
from .jobs import JobStore
from .jsonrpc_client import SignalRpcError
from .nextcloud import NextcloudClient, NextcloudError


def create_parser():
    parser = argparse.ArgumentParser(
        description="Forward Signal messages by email and optionally transcribe voice messages"
    )
    parser.add_argument("--version", action="version",
                        version="%(prog)s " + __version__)
    parser.add_argument("--config-file", help="configuration file")
    parser.add_argument("--signal-account", help="override the configured Signal account")
    parser.add_argument("--rpc-socket", help="override the signal-cli socket")
    parser.add_argument("--state-file", help="override the pending-job state file")
    parser.add_argument("--no-sendmail", action="store_true",
                        help="disable email forwarding")
    parser.add_argument("--keep-attachments", action="store_true",
                        help="do not delete original signal-cli attachments")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--test-email", action="store_true")
    parser.add_argument("--check-nextcloud", action="store_true")
    return parser


def main(argv=None):
    parser = create_parser()
    args = parser.parse_args(argv)
    if args.test_email and args.no_sendmail:
        parser.error("--test-email cannot be combined with --no-sendmail")
    try:
        settings = apply_overrides(
            load_settings(args.config_file, args.signal_account),
            args,
        )
    except ConfigurationError as error:
        print(error, file=sys.stderr)
        return 1

    logging.basicConfig(
        level=logging.DEBUG if settings.debug else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    if args.test_email:
        try:
            deliveries = send_email(settings, "This is a test email from signal-message-filter.")
        except (smtplib.SMTPException, OSError, ValueError) as error:
            print("Test email failed: {}".format(error), file=sys.stderr)
            return 1
        if deliveries:
            print("Test email: {} encrypted, {} encryption-failure notifications sent".format(
                sum(outcome == "encrypted" for outcome in deliveries.values()),
                sum(outcome == "notification" for outcome in deliveries.values()),
            ))
        else:
            print("Test email sent")
        return 0

    nextcloud = None
    if settings.transcription_enabled:
        nextcloud = NextcloudClient(
            settings.nextcloud_url,
            settings.nextcloud_user,
            settings.nextcloud_password,
            verify_tls=settings.verify_tls,
        )
    if args.check_nextcloud:
        if not nextcloud:
            parser.error("--check-nextcloud requires transcription = true")
        try:
            nextcloud.ensure_folder(settings.upload_folder)
            nextcloud.check_task_type()
        except NextcloudError as error:
            print("Nextcloud check failed: {}".format(error), file=sys.stderr)
            return 1
        print("Nextcloud upload folder and transcription provider are ready")
        return 0

    try:
        jobs = JobStore(settings.state_file)
    except (OSError, ValueError) as error:
        print("Cannot load state file {}: {}".format(settings.state_file, error),
              file=sys.stderr)
        return 1

    logging.getLogger(__name__).info(
        "signal-message-filter v%s starting", __version__
    )
    history = None
    try:
        if settings.send_mail:
            history = MessageHistory(settings.history_file, settings.history_retention_days)
        SignalMessageFilterDaemon(settings, nextcloud, jobs, history=history).run()
    except (OSError, sqlite3.Error, SignalRpcError) as error:
        print("signal-message-filter: {}".format(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        if history is not None:
            history.close()
    return 0
