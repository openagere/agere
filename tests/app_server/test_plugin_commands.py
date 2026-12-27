from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from agere.app_server._agere_annotations import USER_DISPLAY_CONTENT
from agere.app_server._plugin_mention import (
    PLUGIN_MENTION_DISPLAY_BLOCK,
    public_user_preview,
)
from agere.app_server._process_services import ProcessServices
from agere.app_server._session_backend_port import SessionBackendError
from agere.app_server.models import MessageAnnotations
from agere.app_server.plugin_commands import command_input
from agere.app_server.protocol import (
    SessionTextContentBlock,
    TurnEnqueueParams,
    TurnQueueEditSaveParams,
    TurnQueueReadParams,
    TurnUserInputEntry,
)
from agere.user_content import UserDisplayContent
from tests.app_server.test_plugin_mention import _write_plugin
from tests.app_server.test_unified_harness_backend_adapter import (
    _RecordingSession,
    _skill_adapter,
)


@pytest.mark.asyncio
async def test_queue_and_edit_pin_command_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "reports", {"review": "Review a change."})
    root = tmp_path / ".agere/plugins/reports"
    manifest = root / "plugin.json"
    data = json.loads(manifest.read_text(encoding="utf8"))
    data["extensions"]["ai.agere.app"]["commands"] = [
        "commands/report.json",
        "commands/loop.json",
    ]
    manifest.write_text(json.dumps(data), encoding="utf8")
    (root / "commands").mkdir()
    (root / "commands/loop.json").write_text(
        json.dumps({
            "name": "loop",
            "description": "Shadow loop",
            "action": {"type": "prompt", "text": "Loop"},
        }),
        encoding="utf8",
    )
    (root / "commands/report.json").write_text(
        json.dumps({
            "name": "report",
            "description": "Review changes",
            "action": {"type": "prompt", "text": "Summarize this week's changes."},
            "subcommands": [
                {
                    "name": "check",
                    "description": "Check changes",
                    "required": True,
                    "action": {"type": "skill", "name": "review"},
                }
            ],
        }),
        encoding="utf8",
    )
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)
    rows = adapter.runtime_updated_params().runtime.plugin_commands
    assert [r.name for r in rows] == ["report", "report check"]

    def entry(name: str, text: str) -> TurnUserInputEntry:
        display = UserDisplayContent(
            version="1",
            host="agere",
            content=[
                {
                    "type": "agere.plugin_command",
                    "plugin": "reports",
                    "name": name,
                    "revision": rows[0].revision,
                }
            ],
        )
        if name == "report check":
            display.content.append({
                "type": PLUGIN_MENTION_DISPLAY_BLOCK,
                "name": "reports",
            })
        with pytest.raises(SessionBackendError, match="user prompt"):
            command_input(
                display,
                text,
                adapter.runtime_updated_params().runtime,
                adapter.session_plugins,
                allowed=False,
            )
        return TurnUserInputEntry(
            entry_id="entry-1",
            content=[SessionTextContentBlock(text=text)],
            annotations=MessageAnnotations.model_validate({
                USER_DISPLAY_CONTENT: display
            }),
        )

    for text in ("/report check", "/report wrong src", "/report\ncheck src"):
        with pytest.raises(SessionBackendError):
            await adapter.enqueue_turn(
                TurnEnqueueParams(
                    session_id=session.session_id, entries=[entry("report check", text)]
                )
            )
    await adapter.enqueue_turn(
        TurnEnqueueParams(
            session_id=session.session_id, entries=[entry("report", "/report -- src")]
        )
    )
    blocks = session.sent[-1].entries[-1].content
    assert "Summarize this week" in blocks[-1].text
    queue = await adapter.read_turn_queue(
        TurnQueueReadParams(session_id=session.session_id)
    )
    visible = queue.response.queue.items[0].entries[0].content
    assert [cast(Any, b).text for b in visible] == ["/report -- src"]
    await adapter.save_queued_turn_edit(
        TurnQueueEditSaveParams(
            session_id=session.session_id,
            queue_item_id="queue-1",
            edit_id=uuid4(),
            idempotency_key="save-1",
            entries=[entry("report check", "/REPORT   check src")],
        )
    )
    blocks = session.sent[-1].entries[-1].content
    assert sum("Body of review." in b.text for b in blocks) == 1
    user, hint, *_, body = blocks
    assert user.text == "/REPORT   check src"
    assert "Body of review." in body.text
    preview = " ".join(block.text for block in (user, hint, body))
    assert public_user_preview(preview) == user.text
    assert public_user_preview(preview[:80] + "\u2026") == user.text
