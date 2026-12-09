import json
import os
import select
import socket
import time
from collections import deque


class SignalRpcError(Exception):
    pass


class SignalRpcResponseError(SignalRpcError):
    pass


class SignalRpcClient:
    def __init__(self, rpc_socket, account, timeout=10):
        self.account = account
        self.timeout = timeout
        self.pending = deque()
        self.next_id = 0
        path = os.path.expandvars(os.path.expanduser(rpc_socket))
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(timeout)
        try:
            self.socket.connect(path)
        except OSError:
            self.socket.close()
            raise
        self.buffer = b""

    def close(self):
        self.socket.close()

    def _read(self, timeout):
        deadline = time.monotonic() + timeout
        while True:
            line, separator, rest = self.buffer.partition(b"\n")
            if separator:
                self.buffer = rest
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError) as error:
                    raise SignalRpcError("Invalid JSON-RPC message") from error
                if not isinstance(message, dict):
                    raise SignalRpcError("Invalid JSON-RPC message")
                return message
            remaining = max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([self.socket], [], [], remaining)
            if not ready:
                return None
            try:
                chunk = self.socket.recv(65536)
            except socket.timeout:
                return None
            except OSError as error:
                raise SignalRpcError("signal-cli JSON-RPC connection error: {}".format(error)) from error
            if not chunk:
                raise SignalRpcError("signal-cli JSON-RPC connection closed")
            self.buffer += chunk

    def request(self, method, params=None):
        self.next_id += 1
        request_id = self.next_id
        payload = dict(params or {})
        payload["account"] = self.account
        request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": payload}
        self.socket.sendall((json.dumps(request) + "\n").encode("utf-8"))
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SignalRpcError("{}: no response from signal-cli".format(method))
            message = self._read(remaining)
            if message is None:
                raise SignalRpcError("{}: no response from signal-cli".format(method))
            if message.get("method") == "receive":
                self.pending.append(message)
                continue
            if message.get("id") != request_id:
                raise SignalRpcError("Unexpected JSON-RPC response")
            if "error" in message:
                raise SignalRpcResponseError("{}: {}".format(method, message["error"]))
            if "result" not in message:
                raise SignalRpcError("{}: response has no result".format(method))
            return message["result"]

    def next_event(self, timeout):
        if self.pending:
            message = self.pending.popleft()
        else:
            message = self._read(timeout)
            if message is None:
                return None
        if message.get("method") != "receive":
            raise SignalRpcError("Unexpected JSON-RPC message")
        params = message.get("params") or {}
        return params.get("result", params)

    def list_contacts(self):
        contacts = self.request("listContacts", {"allRecipients": True})
        if not isinstance(contacts, list):
            raise SignalRpcError("listContacts: expected a list of contacts")
        for contact in contacts:
            if not isinstance(contact, dict):
                raise SignalRpcError("listContacts: invalid contact")
            profile = contact.get("profile") or {}
            if not isinstance(profile, dict):
                raise SignalRpcError("listContacts: invalid profile")
            values = [contact.get(key) for key in ("number", "uuid", "name")]
            values.extend(profile.get(key) for key in ("givenName", "familyName"))
            if any(value is not None and not isinstance(value, str) for value in values):
                raise SignalRpcError("listContacts: invalid contact name or identifier")
        return contacts

    def account_identifiers(self):
        accounts = self.request("listAccounts")
        if not isinstance(accounts, list):
            raise SignalRpcError("listAccounts: expected a list of accounts")
        for account in accounts:
            if not isinstance(account, dict):
                raise SignalRpcError("listAccounts: invalid account")
            if account.get("number") == self.account:
                aci = account.get("aci") or account.get("uuid")
                if not isinstance(aci, str) or not aci:
                    raise SignalRpcError("listAccounts: account has no ACI")
                return {self.account, aci}
        raise SignalRpcError("listAccounts: configured account not found")

    def send_message(self, recipient=None, group_id=None, note_to_self=False,
                     message="", attachment=None, quote_timestamp=None, quote_author=None):
        params = {"message": message}
        if recipient:
            params["recipient"] = [recipient]
        if group_id:
            params["groupId"] = group_id
        if note_to_self:
            params["recipient"] = [self.account]
        if attachment:
            params["attachment"] = [attachment]
        if quote_timestamp is not None:
            params["quoteTimestamp"] = quote_timestamp
        if quote_author:
            params["quoteAuthor"] = quote_author
        result = self.request("send", params)
        for item in result.get("results", []):
            if item.get("type") != "SUCCESS":
                raise SignalRpcResponseError("send: {}".format(item))
        return result.get("timestamp")
