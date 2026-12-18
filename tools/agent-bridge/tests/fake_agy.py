"""A stand-in for `agy acp` in test_acp_session: just enough ACP over stdio, and a look at the
bridge's MCP socket. It writes what it saw to the file named by its first argument."""

from __future__ import annotations

import json
import socket
import sys

log_path = sys.argv[1]
seen: list[object] = []


def send(message: dict[str, object]) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    sys.stdout.flush()


def receive() -> dict[str, object]:
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    message = json.loads(line)
    seen.append(message)
    with open(log_path, "w") as log:
        json.dump(seen, log)
    return message  # type: ignore[no-any-return]


def mcp_tools(path: str) -> list[str]:
    """initialize + tools/list against the bridge's MCP socket, as socat would relay them."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.connect(path)
        stream = sock.makefile("rw")
        stream.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "fake", "version": "0"}}}) + "\n")
        stream.flush()
        json.loads(stream.readline())
        stream.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        stream.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        stream.flush()
        reply = json.loads(stream.readline())
        return [tool["name"] for tool in reply["result"]["tools"]]


socket_path = ""
while True:
    message = receive()
    method, ident, params = message.get("method"), message.get("id"), message.get("params") or {}
    assert isinstance(params, dict)
    if method == "initialize":
        send({"id": ident, "result": {"protocolVersion": 1, "agentInfo": {"name": "fake"}}})
    elif method == "session/new":
        with open(sys.argv[2]) as config:
            server = json.load(config)["mcpServers"]["bridge"]
        socket_path = server["args"][1].removeprefix("UNIX-CONNECT:")
        seen.append({"mcp_tools": mcp_tools(socket_path)})
        send({"id": ident, "result": {"sessionId": "s1", "configOptions": [{
            "id": "model", "category": "model", "currentValue": "gemini-4-carbon-medium",
            "options": [{"value": "gemini-4-carbon-medium"}, {"value": "gemini-4-neon-high"}]}]}})
    elif method == "session/load":
        if params["sessionId"] != "s1":
            send({"id": ident, "error": {"code": -32002, "message": "no such session"}})
            continue
        # The history comes back as updates before the answer.
        send({"method": "session/update", "params": {"sessionId": "s1", "update": {
            "sessionUpdate": "tool_call", "toolCallId": "old", "title": "ls", "kind": "execute",
            "status": "completed", "rawInput": {"command": "ls"}}}})
        send({"id": ident, "result": {}})
    elif method == "session/set_model":
        send({"id": ident, "result": {}})
    elif method == "session/set_config_option":
        send({"id": ident, "result": {}})
    elif method == "session/prompt":
        text = params["prompt"][0]["text"]
        if text == "die":
            sys.exit(3)
        if text == "quota":
            send({"id": ident, "error": {"code": -32603, "message": "RESOURCE_EXHAUSTED: quota"}})
            continue
        send({"method": "session/update", "params": {"sessionId": "s1", "update": {
            "sessionUpdate": "tool_call", "toolCallId": "t1", "title": "ls", "kind": "execute",
            "status": "pending", "rawInput": {"command": "ls -l"}}}})
        send({"method": "session/update", "params": {"sessionId": "s1", "update": {
            "sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"}}})
        send({"id": 900, "method": "session/request_permission", "params": {"sessionId": "s1",
              "toolCall": {"toolCallId": "t2", "title": "rm -r x", "kind": "execute",
                           "rawInput": {"command": "rm -r x"}},
              "options": [{"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                          {"optionId": "no", "name": "Reject", "kind": "reject_once"}]}})
        receive()  # the permission answer
        send({"id": 901, "method": "fs/read_text_file", "params": {"sessionId": "s1", "path": "/etc/passwd"}})
        receive()  # refused
        send({"id": ident, "result": {"stopReason": "end_turn",
                                      "usage": {"inputTokens": 10, "outputTokens": 2}}})
