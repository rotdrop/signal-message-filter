# signal-message-filter

`signal-message-filter` combines Signal-to-email forwarding with optional
Nextcloud voice transcription. One `signal-cli` JSON-RPC client is shared by
both features.

## Installation

Python 3.9 or newer is required.

```sh
python -m pip install .
cp config_default.ini ~/.config/signal-message-filter/config.ini
```

Run with:

```sh
signal-message-filter
```

Email forwarding and transcription are independently optional. Set
`[SWITCHES] sendmail` and `transcription` accordingly. Transcription requires
explicit opt-in because voice data leaves Signal's end-to-end encryption.

For a different subject on original messages containing a voice note, set
`[MAIL] mailsubjectvoice`. It supports the same placeholders as `mailsubject`,
such as `{senderName}`. If unset or empty, `mailsubject` is used. This works
even when transcription is disabled; the separate transcript email keeps its
own `[REPLY] emailsubject`. If signal-cli does not provide `isVoiceNote`,
audio attachments without a filename are treated as voice notes.

For transcript emails, `[REPLY] emailsubject`, `bodyheading`, `quoteheading`,
`transcriptheading` and `mailsignature` support `{senderName}`, `{senderId}`, `{groupName}`,
`{groupId}`, `{timestamp}`, `{timestampRaw}`, `{quotedAuthorName}`,
`{quotedAuthorId}` and `{quotedMessageId}`. Here sender and quote refer to
the original voice message; `{conversationId}` identifies its conversation
and `{replyAuthorId}` and `{receiverId}` identify the local Signal account.
The same values are available in `[MAIL] mailfrom` for transcript emails. Set
a heading empty to omit it. Jobs queued by an older version have no stored
group name.
`transcriptheading` defaults to `Transcript:`; set it empty to omit the label
above the transcript.

`[REPLY] template` controls the Signal reply and accepts `{transcript}`,
`{part}`, `{index}`, `{count}`, `{senderName}`, `{senderId}` and `{timestamp}`
(the original voice-message author and timestamp). The timestamp uses
`[OTHER] timeformat` and the local timezone. The template also accepts literal
UTF-8, `\n`, `\uXXXX` and `\UXXXXXXXX` escapes. Use `\\` for a literal backslash.

Forwarded messages receive a `Message-ID`. Signal replies are threaded using
`In-Reply-To` and `References` when the quoted message was previously forwarded
and its identity can be matched. The SQLite database at `[STATE] historyfile`
stores message identifiers, reference chains and resolved sender names, not
message content. Existing databases are upgraded automatically; older entries
have no stored sender name.
`historyretentiondays` defaults to 0 (keep indefinitely); a positive value
removes entries that many days after forwarding. Replies to expired, missed,
excluded or unidentifiable messages are sent without inferred thread headers.
SQLite reuses freed space but does not automatically shrink the database or
guarantee secure erasure of expired entries; IDs can also remain in newer
messages' reference chains. Chains are limited to the root and 19 recent IDs.
The history cannot reconstruct emails forwarded before this feature was enabled.
When Signal provides UUIDs, matching prefers them over phone numbers; if the
necessary identifier was not recorded, threading may not be possible.

Quoted Signal text is prefixed with `> ` on every line, including blank lines,
so multiline transcripts remain separate from the reply text in email.

For forwarded-message quote headings, `{quotedAuthorName}` uses, in order:
a matching `[CONTACTS]` override (phone number or UUID), a signal-cli contact
name or profile name, the current sender's resolved name when the quote
identifies that same sender, the quoted message's stored sender name, or
`unknown`. Stored names use the same account, conversation, author and
timestamp checks as email threading, including retention and ambiguity checks.
Sender names also use `[CONTACTS]` overrides and signal-cli names before the
incoming message's sender name. signal-cli names are cached for five minutes.
Lookup failures are logged and forwarding continues using cached names and
the remaining fallbacks.

Transcript emails also reference their original email, including its reference
chain. Sent Signal transcripts are recorded in the threading history, so a
Signal reply to a transcript references the transcript email. This requires
successful Signal and email delivery and `listAccounts` access to resolve the
gateway's own Signal identity. Already completed transcripts from older versions
cannot be linked retroactively because their sent Signal timestamps were not
stored. Multiple transcripts reference the same original. Explicit `[HEADERS]`
values apply to both forwarded messages and transcript emails, with the
corresponding message's placeholders (for example,
`X-Signal-Forwarded-For = {receiverId}`). They take precedence for forwarded
messages, where a configured `Message-ID` must be unique for each original.
Transcript emails instead use their own `Message-ID`, `In-Reply-To` and
`References` to preserve threading, regardless of configured values. Existing
queued jobs without an original email ID cannot be threaded this way. Thread
display depends on the mail client.
If the original SMTP submission fails, the transcript may reference an email
that was not delivered.

## Features

- Forwards text and attachments to SMTP immediately.
- Supports direct chats, groups, Note to Self and linked-device sent-message syncs.
- Stages voice attachments in an application-owned spool before cleanup.
- Persists transcription jobs and delivery state for restart recovery.
- Posts transcripts as quoted replies and optionally sends a separate transcript email.
- Tracks Signal and email delivery independently, preventing a successful output
  from being deliberately repeated.

## Signal setup

Use signal-cli daemon mode with a Unix socket. The default socket is
`$XDG_RUNTIME_DIR/signal-cli/socket`; configure `[SIGNAL] rpcsocket` to match.
Do not use `--receive-mode=manual` and do not pass `--ignore-attachments`.

## Optional email encryption

Install GnuPG (`gpg`, for example `apt install gnupg` on Debian/Ubuntu), then
enable encryption and map each address in `addr_list` to its public-key file:

```ini
[MAIL]
encrypt = True
addr_list = alice@example.com, bob@example.com

[GPG_KEYS]
alice@example.com = $HOME/.config/signal-message-filter/alice.asc
bob@example.com = $HOME/.config/signal-message-filter/bob.asc
```

Obtain and verify each recipient's public key independently. Export one primary
key, including its subkeys, per file (for example
`gpg --armor --export FINGERPRINT > alice.asc`). ASCII-armored and binary exports
are supported; paths expand `$VARIABLES` and `~`. Address matching is
case-insensitive. Files must be readable by the service user. The configured file
is the authority for that address; its key's user IDs need not match the address.
No private keys are needed on the forwarding service.

When enabled, original forwards, transcript emails and `--test-email` are sent
separately to each recipient as PGP/MIME, encrypting the body and all included
attachments. Each recipient needs only their own private key and an
OpenPGP-capable mail client. Encryption uses an isolated temporary keyring,
without changing the user's keyring or downloading keys. Signing is not included.
The default `encrypt = False` preserves unencrypted delivery.

If a key is missing, unreadable, expired, revoked or otherwise unusable (or GnuPG
cannot encrypt), that recipient receives a plaintext failure notification with
a generic subject, no original content, attachments, custom headers or threading
headers. Other recipients still receive their encrypted copies. A successfully
sent notification counts as delivery; fixing its key does not automatically
resend the original message. SMTP failures are logged, and transcript retries
persist successful recipients individually, including notifications, so they are
not deliberately sent again after a restart. Original forwards have no retry
queue. `--test-email` reports encrypted deliveries and notifications separately.

Email headers, including the configured sender, subject and threading identifiers,
remain visible on encrypted messages. Notifications retain the configured sender;
use a sender address without Signal-specific placeholders to avoid exposing
metadata there. Encryption does not protect local attachments/spool files or data
sent to Nextcloud.

## Nextcloud setup

Set `[NEXTCLOUD] url`, `user`, and either `password` or `passwordfile`.
The application creates the upload folder and submits `core:audio2text`
transcription tasks. Use `--check-nextcloud` to verify the provider.

```sh
signal-message-filter --check-nextcloud
```

## Command line

- `--config-file PATH`
- `--signal-account NUMBER`
- `--rpc-socket PATH`
- `--state-file PATH`
- `--no-sendmail`
- `--keep-attachments`
- `--test-email`
- `--check-nextcloud`
- `--debug`

## Security and limitations

Restrict the signal-cli socket and the spool/state directories to trusted users.
The message history contains Signal identifiers and email message IDs; its
database is created with owner-only permissions.
SMTP and Nextcloud transport/privacy requirements remain deployment decisions.
There is no replay for missed Unix-socket notifications. Own-device sends follow
signal-cli notification limitations. A crash or lost acknowledgement after an
external send may result in a duplicate; delivery is retryable, not exactly once.

## Development

```sh
python -m unittest discover -s tests
```

## Source attribution and licenses

This project was migrated from:

- `rotdrop/signalmail`, source revision `70f0c24a2431fc91019cfddd4a192b96074caa93`,
  GNU GPLv3.
- `rotdrop/signal-voice-transcriber`, source revision
  `990acd950b5d8b733274e37ea7ddbca8bc067ae5`, GNU AGPLv3.

Those source projects remain unchanged. Reused GPLv3 and AGPLv3 code is
distributed in this repository according to its original license obligations.
Section 13 of AGPLv3 is relevant to the network-server combined work. Adding
an AGPLv3 repository license does not relicense GPLv3 portions.
