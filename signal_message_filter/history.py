import os
import sqlite3
import time

from .config import expand_path


class MessageHistory:
    def __init__(self, path, retention_days=0, clock=None):
        self.path = expand_path(path)
        self.retention_seconds = retention_days * 86400
        self.clock = clock or time.time
        self.next_cleanup = 0
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, mode=0o700, exist_ok=True)
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        self.connection = sqlite3.connect(self.path)
        try:
            with self.connection:
                self.connection.executescript("""
                    CREATE TABLE IF NOT EXISTS messages (
                        id INTEGER PRIMARY KEY,
                        account TEXT NOT NULL,
                        timestamp INTEGER NOT NULL,
                        message_id TEXT NOT NULL,
                        references_header TEXT NOT NULL,
                        sender_name TEXT NOT NULL DEFAULT '',
                        created REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS messages_lookup
                        ON messages (account, timestamp);
                    CREATE INDEX IF NOT EXISTS messages_created ON messages (created);
                    CREATE TABLE IF NOT EXISTS identities (
                        message INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                        kind TEXT NOT NULL,
                        value TEXT NOT NULL,
                        PRIMARY KEY (message, kind, value)
                    );
                """)
                columns = {
                    row[1] for row in self.connection.execute("PRAGMA table_info(messages)")
                }
                if "sender_name" not in columns:
                    self.connection.execute(
                        "ALTER TABLE messages ADD COLUMN sender_name TEXT NOT NULL DEFAULT ''"
                    )
            self.connection.execute("PRAGMA foreign_keys = ON")
            self._cleanup()
        except BaseException:
            self.connection.close()
            raise

    def close(self):
        self.connection.close()

    def _cleanup(self):
        now = self.clock()
        if self.retention_seconds and now >= self.next_cleanup:
            with self.connection:
                self.connection.execute(
                    "DELETE FROM messages WHERE created < ?",
                    (now - self.retention_seconds,),
                )
            self.next_cleanup = now + 86400

    def find(self, account, timestamp, conversations, authors):
        if not timestamp or not conversations or not authors:
            return None
        self._cleanup()
        conversation_params = ",".join("?" for _ in conversations)
        author_params = ",".join("?" for _ in authors)
        rows = self.connection.execute(
            """SELECT message_id, references_header, sender_name FROM messages m
               WHERE account = ? AND timestamp = ?
               AND EXISTS (SELECT 1 FROM identities i WHERE i.message = m.id
                   AND i.kind = 'conversation' AND i.value IN ({}))
               AND EXISTS (SELECT 1 FROM identities i WHERE i.message = m.id
                   AND i.kind = 'author' AND i.value IN ({}))
               AND (? = 0 OR created >= ?) LIMIT 2""".format(
                conversation_params, author_params
            ),
            (account, timestamp, *conversations, *authors,
             self.retention_seconds, self.clock() - self.retention_seconds),
        ).fetchall()
        return rows[0] if len(rows) == 1 else None

    def put(self, account, timestamp, conversations, authors, message_id, references,
            sender_name=""):
        if not conversations or not authors:
            return
        self._cleanup()
        with self.connection:
            cursor = self.connection.execute(
                """INSERT INTO messages
                   (account, timestamp, message_id, references_header, sender_name, created)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (account, timestamp, message_id, references, sender_name, self.clock()),
            )
            self.connection.executemany(
                "INSERT INTO identities (message, kind, value) VALUES (?, ?, ?)",
                [(cursor.lastrowid, kind, value)
                 for kind, values in (("conversation", conversations), ("author", authors))
                 for value in set(values) if value],
            )
