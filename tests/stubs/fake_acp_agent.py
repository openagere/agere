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


def main() -> int:
    scenario: dict[str, Any] = json.loads(os.environ.get("FAKE_ACP_SCENARIO", "{}"))
    log_path = os.environ.get("FAKE_ACP_LOG")
    log = open(log_path, "a", encoding="utf-8") if log_path else None
    session_id = "fake-session-1"
    signed_in = False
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
                    "agentCapabilities": scenario.get("capabilities", {}),
                    "authMethods": scenario.get("authMethods", []),
                },
            )
        elif method == "authenticate":
            signed_in = message["params"]["methodId"] == scenario.get("authId")
            _reply(message["id"], {})
        elif method == "session/close":
            _reply(message["id"], {})
        elif method == "session/set_config_option":
            config_id = message["params"]["configId"]
            value = str(message["params"].get("value", ""))
            applied = scenario.get("appliedByValue", {}).get(
                f"{config_id}:{value}",
                scenario.get("appliedById", {}).get(
                    config_id, scenario.get("applied", [])
                ),
            )
            _reply(message["id"], {"configOptions": applied})
        elif method in {"session/new", "session/load"}:
            if method == "session/load":
                _updates(session_id, list(scenario.get("replay", [])))
            if scenario.get("authId") and not signed_in:
                _send({
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32000, "message": "Authentication required"},
                })
                continue
            if "configOptions" in scenario:
                _reply(
                    message["id"],
                    {
                        "sessionId": session_id,
                        "configOptions": scenario["configOptions"],
                    },
                )
                continue
            modes = scenario.get("modes", ["ask", "plan"])
            _reply(
                message["id"],
                {
                    **({"sessionId": session_id} if method == "session/new" else {}),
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
                    {
                        "stopReason": scenario.get("stopReason", "end_turn"),
                        "usage": scenario.get("usage"),
                    },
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
