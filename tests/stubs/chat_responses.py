from __future__ import annotations

import json
from typing import Any


def chat_completion(
    content: str,
    *,
    prompt_tokens: int = 100,
    completion_tokens: int = 50,
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "id": "cmpl_test",
        "created": 1234567890,
        "model": "devstral-latest",
        "object": "chat.completion",
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls" if tool_calls else "stop",
                "message": {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": tool_calls,
                },
            }
        ],
    }


def chat_sse_payload(
    content: str,
    tool_calls: list[dict[str, Any]] | None,
    *,
    finish_reason: str | None = None,
    completion_tokens: int = 50,
) -> bytes:
    """One streamed chat completion, the way the Agere API sends it."""
    response = chat_completion(
        content, tool_calls=tool_calls, completion_tokens=completion_tokens
    )
    response["model"] = "test-model"
    response["object"] = "chat.completion.chunk"
    choice = response["choices"][0]
    message = choice.pop("message")
    if tool_calls is None:
        message.pop("tool_calls")
    choice["delta"] = message
    if finish_reason is not None:
        choice["finish_reason"] = finish_reason
    return b"data: " + json.dumps(response).encode() + b"\n\ndata: [DONE]"


def openai_responses_sse_payload(
    content: str,
    tool_calls: list[dict[str, Any]] | None = None,
    *,
    input_tokens: int = 100,
    output_tokens: int = 50,
    reasoning: dict[str, Any] | None = None,
) -> bytes:
    """One streamed OpenAI Responses API completion."""
    output_items: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = [
        {
            "type": "response.created",
            "response": {
                "id": "resp_test",
                "model": "gpt-4.1",
                "usage": {"input_tokens": input_tokens, "output_tokens": 0},
            },
        }
    ]
    idx = 0
    if reasoning is not None:
        output_items.append(reasoning)
        events.append({
            "type": "response.output_item.done",
            "output_index": idx,
            "item": reasoning,
        })
        idx += 1
    if tool_calls:
        for tc in tool_calls:
            fn = tc.get("function") or {}
            item = {
                "type": "function_call",
                "call_id": tc.get("id", f"call-{idx}"),
                "name": fn.get("name", ""),
                "arguments": fn.get("arguments", "{}"),
            }
            output_items.append(item)
            events.append({
                "type": "response.output_item.done",
                "output_index": idx,
                "item": item,
            })
            idx += 1
    if content:
        events.append({
            "type": "response.output_text.delta",
            "output_index": idx,
            "delta": content,
        })
        output_items.append({"type": "message", "role": "assistant"})
    elif not output_items:
        output_items.append({"type": "message", "role": "assistant"})
    events.append({
        "type": "response.completed",
        "response": {
            "id": "resp_test",
            "model": "gpt-4.1",
            "status": "completed",
            "output": output_items,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
    })
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
