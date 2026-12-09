import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from signal_message_filter.jsonrpc_client import SignalRpcClient, SignalRpcError


def notification(text):
    return {"method": "receive", "params": {
        "account": "+123", "envelope": {"dataMessage": {"message": text}},
    }}


def encode(message):
    return json.dumps(message).encode() + b"\n"


class SignalRpcTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = str(Path(directory.name) / "socket")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(path)
        listener.listen()
        self.client = SignalRpcClient(path, "+123", timeout=0.1)
        self.addCleanup(self.client.close)
        self.peer, _ = listener.accept()
        self.addCleanup(self.peer.close)

    def test_idle_timeouts_preserve_partial_and_buffered_notifications(self):
        self.assertIsNone(self.client.next_event(0.01))
        self.assertIsNone(self.client.next_event(0.01))
        first = encode(notification("first"))
        self.peer.sendall(first[:10])
        self.assertIsNone(self.client.next_event(0.01))
        self.peer.sendall(first[10:] + encode(notification("second")))
        self.assertEqual(self.client.next_event(1)["envelope"]["dataMessage"]["message"], "first")
        self.assertEqual(self.client.next_event(0)["envelope"]["dataMessage"]["message"], "second")
        self.assertIsNone(self.client.next_event(0.01))

    def test_request_after_idle_queues_notifications(self):
        self.assertIsNone(self.client.next_event(0.01))
        failures = []

        def serve():
            try:
                with self.peer.makefile("rb") as stream:
                    request = json.loads(stream.readline())
                    self.peer.sendall(
                        encode(notification("queued"))
                        + encode({"id": request["id"], "result": {"ok": True}})
                    )
            except Exception as error:
                failures.append(error)

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            self.assertEqual(self.client.request("example"), {"ok": True})
            self.assertEqual(
                self.client.next_event(0)["envelope"]["dataMessage"]["message"], "queued"
            )
        finally:
            thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])

    def test_request_timeout_and_disconnect_are_explicit(self):
        with self.assertRaisesRegex(SignalRpcError, "no response"):
            self.client.request("example")
        self.peer.close()
        with self.assertRaisesRegex(SignalRpcError, "connection"):
            self.client.next_event(0.1)

    def test_list_contacts_includes_known_recipients(self):
        with patch.object(self.client, "request", return_value=[
            {"number": "+456", "uuid": "alice-uuid", "name": "Contact Alice",
             "profile": {"givenName": "Profile", "familyName": "Alice"}},
            {"number": None, "uuid": "bob-uuid", "name": "",
             "profile": {"givenName": "Bob", "familyName": "Example"}},
            {"number": "+789", "uuid": "unnamed-uuid", "profile": None},
        ]) as request:
            self.assertEqual(self.client.list_contacts(), request.return_value)
        request.assert_called_once_with("listContacts", {"allRecipients": True})

    def test_invalid_contact_responses_are_explicit(self):
        for result in ({}, [None], [{"profile": "invalid"}], [{"name": 42}]):
            with self.subTest(result=result):
                with patch.object(self.client, "request", return_value=result):
                    with self.assertRaises(SignalRpcError):
                        self.client.list_contacts()
