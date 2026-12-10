import configparser
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Tuple


DEFAULT_CONFIG_FILE = "$HOME/.config/signal-message-filter/config.ini"
DEFAULT_STATE_FILE = "$HOME/.local/state/signal-message-filter/jobs.json"
DEFAULT_HISTORY_FILE = "$HOME/.local/state/signal-message-filter/message-history.sqlite3"
DEFAULT_SPOOL_DIR = "$HOME/.local/state/signal-message-filter/spool"
DEFAULT_RPC_SOCKET = "$XDG_RUNTIME_DIR/signal-cli/socket"
DEFAULT_TRANSCRIPT_HEADING = (
    "Signal voice transcript for {senderName} ({senderId}), sent {timestamp}:"
)
DEFAULT_TRANSCRIPT_QUOTE_HEADING = (
    "In reply to the voice message in conversation {conversationId}."
)


class ConfigurationError(Exception):
    pass


def expand_path(path):
    return os.path.expanduser(os.path.expandvars(path))


@dataclass(frozen=True)
class Settings:
    signal_number: str
    rpc_socket: str = DEFAULT_RPC_SOCKET
    signal_data_path: str = "$HOME/.local/share/signal-cli/"

    send_mail: bool = True
    mail_from: str = ""
    mail_subject: str = "New Signal message"
    mail_subject_voice: str = ""
    recipients: str = ""
    smtp_server: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    max_attachment_size: float = 5.0
    encrypt_mail: bool = False
    gpg_keys: Tuple[Tuple[str, str], ...] = ()

    transcription_enabled: bool = False
    nextcloud_url: str = ""
    nextcloud_user: str = ""
    nextcloud_password: str = ""
    verify_tls: bool = True
    upload_folder: str = "Signal Voice Messages"
    poll_interval: float = 30.0
    transcript_timeout: float = 86400.0
    cleanup: bool = True
    transcribe: str = "voicenotes"
    include_own: bool = True
    include_groups: bool = True
    quote: bool = True
    reply_template: str = "Voice transcript{part}:\n{transcript}"
    transcript_email_subject: str = "Signal voice transcript"
    transcript_body_heading: str = DEFAULT_TRANSCRIPT_HEADING
    transcript_quote_heading: str = DEFAULT_TRANSCRIPT_QUOTE_HEADING
    transcript_text_heading: str = "Transcript:"
    transcript_mail_signature: str = ""
    failure_text: str = ""

    delete_attachments: bool = False
    state_file: str = DEFAULT_STATE_FILE
    history_file: str = DEFAULT_HISTORY_FILE
    history_retention_days: int = 0
    spool_dir: str = DEFAULT_SPOOL_DIR
    debug: bool = False
    autoreply: str = ""
    no_autoreply: bool = False
    body_heading: str = "New Signal message from {senderName} ({senderId}), sent {timestamp}:"
    quote_heading: str = "In reply to {quotedAuthorName} ({quotedAuthorId}):"
    mail_signature: str = ""
    time_format: str = "%Y-%m-%d %H:%M:%S %Z"
    contacts: Tuple[Tuple[str, str], ...] = ()
    exclude_senders: Tuple[str, ...] = ()
    exclude_conversations: Tuple[str, ...] = ()
    headers: Tuple[Tuple[str, str], ...] = ()

    @property
    def attachment_path(self):
        return os.path.join(expand_path(self.signal_data_path), "attachments")


def _password(section, config_path):
    password = section.get("password", "")
    password_file = section.get("passwordfile", "")
    if password_file:
        try:
            with open(expand_path(password_file), encoding="utf-8") as stream:
                password = stream.read().strip()
        except OSError as error:
            raise ConfigurationError(
                "Cannot read password file: {}".format(error)
            ) from error
    return password


def _decode_reply_template(template):
    def decode(match):
        escape = match.group(1)
        if escape == "\\":
            return "\\"
        if escape == "n":
            return "\n"
        if escape in ("u", "U"):
            raise ValueError("invalid Unicode escape in [REPLY] template")
        try:
            codepoint = int(escape[1:], 16)
            if 0xD800 <= codepoint <= 0xDFFF:
                raise ValueError("surrogate code point")
            return chr(codepoint)
        except ValueError as error:
            raise ValueError("invalid Unicode escape in [REPLY] template") from error

    return re.sub(r"\\(\\|n|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|[uU])", decode, template)


def load_settings(config_file=None, signal_account=None):
    config_path = Path(expand_path(str(config_file or DEFAULT_CONFIG_FILE)))
    if not config_path.is_file():
        raise ConfigurationError("Configuration error -- {} not found".format(config_path))

    config = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    config.optionxform = str
    try:
        config.read(str(config_path), encoding="utf-8")
    except configparser.Error as error:
        raise ConfigurationError("Configuration error -- {}".format(error)) from error

    for section in ("SIGNAL", "MAIL", "NEXTCLOUD", "SWITCHES", "STATE"):
        if not config.has_section(section):
            config.add_section(section)
    signal = config["SIGNAL"]
    mail = config["MAIL"]
    nc = config["NEXTCLOUD"]
    switches = config["SWITCHES"]
    state = config["STATE"]
    reply = config["REPLY"] if config.has_section("REPLY") else config["DEFAULT"]
    other = config["OTHER"] if config.has_section("OTHER") else config["DEFAULT"]

    account = signal_account or signal.get("signalnumber", "")
    if not account:
        raise ConfigurationError("Configuration error -- [SIGNAL] signalnumber is required")

    send_mail = switches.getboolean("sendmail", fallback=True)
    transcription = switches.getboolean("transcription", fallback=False)
    if send_mail:
        required = ("mailfrom", "mailsubject", "addr_list", "smtpserver")
        missing = [key for key in required if not mail.get(key, "").strip()]
        if missing:
            raise ConfigurationError(
                "Configuration error -- email enabled but [MAIL] is missing: {}".format(
                    ", ".join(missing)
                )
            )
    if transcription:
        if not nc.get("url") or not nc.get("user"):
            raise ConfigurationError(
                "Configuration error -- transcription enabled but [NEXTCLOUD] url/user are missing"
            )
        password = _password(nc, config_path)
        if not password:
            raise ConfigurationError(
                "Configuration error -- transcription enabled but Nextcloud password/passwordfile is missing"
            )
    else:
        password = _password(nc, config_path) if nc.get("passwordfile") else nc.get("password", "")

    mode = signal.get("transcribe", "voicenotes").strip().lower()
    if mode not in ("voicenotes", "audio"):
        raise ConfigurationError("[SIGNAL] transcribe must be voicenotes or audio")
    exclude_senders = tuple(
        key for key, _ in config.items("EXCLUDE_SENDERS")
    ) if config.has_section("EXCLUDE_SENDERS") else ()
    exclude_conversations = tuple(
        key for key, _ in config.items("EXCLUDE_CONVERSATIONS")
    ) if config.has_section("EXCLUDE_CONVERSATIONS") else ()

    try:
        settings = Settings(
            signal_number=account,
            rpc_socket=signal.get("rpcsocket", DEFAULT_RPC_SOCKET),
            signal_data_path=signal.get("signalconfigpath",
                                         signal.get("signalsettingspath",
                                                    "$HOME/.local/share/signal-cli/")),
            send_mail=send_mail,
            mail_from=mail.get("mailfrom", ""),
            mail_subject=mail.get("mailsubject", "New Signal message"),
            mail_subject_voice=mail.get("mailsubjectvoice", "") or "",
            recipients=mail.get("addr_list", ""),
            smtp_server=mail.get("smtpserver", ""),
            smtp_port=int(mail.get("smtpport", "587")),
            smtp_user=mail.get("smtpuser", ""),
            smtp_password=mail.get("smtppassword", ""),
            max_attachment_size=float(mail.get("max_attachmentsize", "5")),
            encrypt_mail=mail.getboolean("encrypt", fallback=False),
            gpg_keys=tuple(
                (address.casefold(), expand_path(path or ""))
                for address, path in config.items("GPG_KEYS")
            ) if config.has_section("GPG_KEYS") else (),
            transcription_enabled=transcription,
            nextcloud_url=nc.get("url", "").rstrip("/"),
            nextcloud_user=nc.get("user", ""),
            nextcloud_password=password,
            verify_tls=nc.getboolean("verifytls", fallback=True),
            upload_folder=nc.get("uploadfolder", "Signal Voice Messages").strip("/"),
            poll_interval=nc.getfloat("pollinterval", fallback=30.0),
            transcript_timeout=nc.getfloat("timeout", fallback=86400.0),
            cleanup=nc.getboolean("cleanup", fallback=True),
            transcribe=mode,
            include_own=signal.getboolean("includeown", fallback=True),
            include_groups=signal.getboolean("includegroups", fallback=True),
            quote=reply.getboolean("quote", fallback=True),
            reply_template=_decode_reply_template(
                reply.get("template", "Voice transcript{part}:\n{transcript}")
            ),
            transcript_email_subject=reply.get("emailsubject", "Signal voice transcript"),
            transcript_body_heading=reply.get("bodyheading", DEFAULT_TRANSCRIPT_HEADING),
            transcript_quote_heading=reply.get("quoteheading", DEFAULT_TRANSCRIPT_QUOTE_HEADING),
            transcript_text_heading=reply.get("transcriptheading", "Transcript:"),
            transcript_mail_signature=reply.get("mailsignature", ""),
            failure_text=reply.get("failuretext", "").replace("\\n", "\n"),
            delete_attachments=switches.getboolean("deleteattachments", fallback=False),
            state_file=state.get("statefile", DEFAULT_STATE_FILE),
            history_file=state.get("historyfile", DEFAULT_HISTORY_FILE),
            history_retention_days=state.getint("historyretentiondays", fallback=0),
            spool_dir=state.get("spooldir", DEFAULT_SPOOL_DIR),
            debug=switches.getboolean("debug", fallback=False),
            autoreply=other.get("autoreply", ""),
            no_autoreply=switches.getboolean("noautoreply", fallback=False),
            body_heading=mail.get("bodyheading",
                                  "New Signal message from {senderName} ({senderId}), sent {timestamp}:"),
            quote_heading=mail.get("quoteheading",
                                   "In reply to {quotedAuthorName} ({quotedAuthorId}):"),
            mail_signature=mail.get("mailsignature", ""),
            time_format=other.get("timeformat", "%Y-%m-%d %H:%M:%S %Z"),
            contacts=tuple(config.items("CONTACTS")) if config.has_section("CONTACTS") else (),
            exclude_senders=exclude_senders,
            exclude_conversations=exclude_conversations,
            headers=tuple(config.items("HEADERS")) if config.has_section("HEADERS") else (),
        )
    except ValueError as error:
        raise ConfigurationError("Configuration error -- {}".format(error)) from error

    if settings.poll_interval <= 0 or settings.transcript_timeout <= 0:
        raise ConfigurationError("[NEXTCLOUD] pollinterval and timeout must be positive")
    if settings.history_retention_days < 0:
        raise ConfigurationError("[STATE] historyretentiondays must not be negative")
    return settings


def apply_overrides(settings, args):
    updates = {}
    if getattr(args, "no_sendmail", False):
        updates["send_mail"] = False
    if getattr(args, "debug", False):
        updates["debug"] = True
    if getattr(args, "rpc_socket", None):
        updates["rpc_socket"] = args.rpc_socket
    if getattr(args, "state_file", None):
        updates["state_file"] = args.state_file
    if getattr(args, "keep_attachments", False):
        updates["delete_attachments"] = False
    return replace(settings, **updates)
