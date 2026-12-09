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
and `{replyAuthorId}` identifies the local Signal account. The same values
are available in `[MAIL] mailfrom` for transcript emails. Set a heading
empty to omit it. Jobs queued by an older version have no stored group name.
`transcriptheading` defaults to `Transcript:`; set it empty to omit the label
above the transcript.

`[REPLY] template` controls the Signal reply and accepts `{transcript}`,
`{part}`, `{index}`, `{count}`, `{senderName}` and `{senderId}` (the original
voice-message author). It also accepts literal UTF-8, `\n`, `\uXXXX` and
`\UXXXXXXXX` escapes. Use `\\` for a literal backslash.

When email and transcription are enabled, the original email receives a
`Message-ID` and transcript emails reference it in `In-Reply-To` and
`References`. Multiple transcripts reference the same original. If
`[HEADERS]` supplies a `Message-ID`, that value is used instead; it must
be unique for each original message. Existing queued jobs without an
original email ID cannot be threaded this way. Thread display depends on
the mail client. If the original SMTP submission fails, the transcript may
reference an email that was not delivered.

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
