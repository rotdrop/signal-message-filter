import json
import os
import socket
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
            self.stream = self.socket.makefile("rb")
        except OSError:
            self.socket.close()
            raise

    def close(self):
        try:
            self.stream.close()
        finally:
            self.socket.close()

    def _read(self):
        line = self.stream.readline()
        if not line:
            raise SignalRpcError("signal-cli JSON-RPC connection closed")
        try:
            message = json.loads(line)
        except (ValueError, UnicodeDecodeError) as error:
            raise SignalRpcError("Invalid JSON-RPC message") from error
        if not isinstance(message, dict):
            raise SignalRpcError("Invalid JSON-RPC message")
        return message

    def request(self, method, params=None):
        self.next_id += 1
        request_id = self.next_id
        payload = dict(params or {})
        payload["account"] = self.account
        request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": payload}
        self.socket.sendall((json.dumps(request) + "\n").encode("utf-8"))
        while True:
            message = self._read()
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
            self.socket.settimeout(timeout)
            try:
                message = self._read()
            except socket.timeout:
                return None
        if message.get("method") != "receive":
            raise SignalRpcError("Unexpected JSON-RPC message")
        params = message.get("params") or {}
        return params.get("result", params)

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
