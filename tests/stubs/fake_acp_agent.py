"""A fake ACP agent process, for the host's ACP client tests.

It speaks the Agent Client Protocol over stdio: newline-delimited JSON-RPC 2.0
messages with camelCase fields. What it does is read from ``FAKE_ACP_SCENARIO``
(a JSON object): the updates a prompt sends, whether it asks for permission,
and the modes it offers. Every message it receives is appended to
``FAKE_ACP_LOG`` when that names a file, so a test can see what was sent.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

_PERMISSION_REQUEST_ID = 9001


def _send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def _reply(request_id: Any, result: dict[str, Any]) -> None:
    _send({"jsonrpc": "2.0", "id": request_id, "result": result})


def _notify(method: str, params: dict[str, Any]) -> None:
    _send({"jsonrpc": "2.0", "method": method, "params": params})


def _updates(session_id: str, updates: list[dict[str, Any]]) -> None:
    for update in updates:
        _notify("session/update", {"sessionId": session_id, "update": update})


def _read(server: dict[str, Any], path: str, query: str | None = None) -> str:
    import httpx

    assert server["url"].startswith("http://127.0.0.1:")
    headers = {item["name"]: item["value"] for item in server["headers"]}
    headers["Accept"] = "application/json, text/event-stream"
    response = httpx.post(
        server["url"],
        headers=headers,
        trust_env=False,
        timeout=10,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path": path}}
            if query is None
            else {"name": "search_file", "arguments": {"path": path, "query": query}},
        },
    )
    return str(response.json()["result"]["content"][0]["text"])


def main() -> int:
    scenario: dict[str, Any] = json.loads(os.environ.get("FAKE_ACP_SCENARIO", "{}"))
    log_path = os.environ.get("FAKE_ACP_LOG")
    log = open(log_path, "a", encoding="utf-8") if log_path else None
    session_id = "fake-session-1"
    servers: list[dict[str, Any]] = []
    pending_prompt: Any = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        if log is not None:
            log.write(json.dumps(message) + "\n")
            log.flush()
        method = message.get("method")
        if method is None:
            # The host's answer to a permission request this agent sent.
            if pending_prompt is not None:
                outcome = message.get("result", {}).get("outcome", {})
                outcome_type = outcome.get("outcome")
                option_id = outcome.get("optionId")
                allowed = outcome_type == "selected" and option_id == "allow"
                rejected = outcome_type == "selected" and option_id == "deny"
                stop = scenario.get("stopReason", "end_turn")
                if allowed:
                    _updates(session_id, list(scenario.get("afterAllowUpdates", [])))
                    _reply(pending_prompt, {"stopReason": stop})
                elif rejected and scenario.get("continueAfterDeny"):
                    _updates(session_id, list(scenario.get("afterDenyUpdates", [])))
                    _reply(pending_prompt, {"stopReason": stop})
                elif outcome_type == "cancelled":
                    _reply(pending_prompt, {"stopReason": "cancelled"})
                else:
                    _reply(pending_prompt, {"stopReason": "refusal"})
                pending_prompt = None
            continue
        if method == "initialize":
            if scenario.get("hangInitialize"):
                continue
            _reply(
                message["id"],
                {
                    "protocolVersion": 1,
                    "agentCapabilities": {"mcpCapabilities": {"http": True}},
                    "authMethods": [],
                },
            )
        elif method == "session/new":
            servers = message["params"].get("mcpServers", [])
            if path := scenario.get("readBeforeMode"):
                if _read(servers[0], path) != "Tool unavailable for this request":
                    return 3
            modes = scenario.get("modes", ["ask", "plan"])
            _reply(
                message["id"],
                {
                    "sessionId": session_id,
                    "modes": {
                        "currentModeId": modes[0],
                        "availableModes": [
                            {"id": mode, "name": mode.title()} for mode in modes
                        ],
                    },
                },
            )
        elif method == "session/set_mode":
            _reply(message["id"], {})
        elif method == "session/prompt":
            _updates(session_id, list(scenario.get("beforeRead", [])))
            if path := scenario.get("read"):
                _updates(
                    session_id,
                    [
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {
                                "type": "text",
                                "text": _read(servers[0], path, scenario.get("query")),
                            },
                        }
                    ],
                )
            _updates(session_id, list(scenario.get("updates", [])))
            if scenario.get("permission"):
                pending_prompt = message["id"]
                tool_call: dict[str, Any] = {
                    "toolCallId": "tool-1",
                    "title": scenario.get("permissionTitle", "write"),
                }
                if "permissionKind" in scenario:
                    tool_call["kind"] = scenario["permissionKind"]
                if "permissionRawInput" in scenario:
                    tool_call["rawInput"] = scenario["permissionRawInput"]
                _send({
                    "jsonrpc": "2.0",
                    "id": _PERMISSION_REQUEST_ID,
                    "method": "session/request_permission",
                    "params": {
                        "sessionId": session_id,
                        "toolCall": tool_call,
                        "options": [
                            {
                                "optionId": "allow",
                                "name": "Allow",
                                "kind": "allow_once",
                            },
                            {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                        ],
                    },
                })
            elif scenario.get("waitForCancel"):
                pending_prompt = message["id"]
            else:
                _reply(
                    message["id"],
                    {"stopReason": scenario.get("stopReason", "end_turn")},
                )
        elif method == "session/cancel":
            if pending_prompt is not None:
                _reply(pending_prompt, {"stopReason": "cancelled"})
                pending_prompt = None
    if log is not None:
        log.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
