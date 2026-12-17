from __future__ import annotations

from typing import Literal

from agere.app_server._input_report import (
    InputReport,
    QueuedSkillCalls,
    SkillCall,
    skill_calls,
)
from agere.app_server._plugin_mention import PluginMentionReport
from agere.app_server.models import RegistryRefView, SkillSummary
from agere.core.skills.models import SkillSource


def test_a_leading_name_is_a_command_and_a_later_one_a_mention() -> None:
    skills = [
        SkillSummary(name="code-review", description="", prompt=""),
        SkillSummary(
            name="deploy",
            description="",
            prompt="",
            source="registry",
            registry=RegistryRefView(skill_id="id-deploy", version=2),
        ),
    ]

    calls = skill_calls(
        "/code-review then /deploy it",
        [("code-review", "body"), ("deploy", "body")],
        skills,
    )

    # The registry skill's id is not reported with the call: ``skill_identity``
    # names only its source.
    assert [call.properties() for call in calls] == [
        {"trigger": "command", "skill_source": "local"},
        {"trigger": "mention", "skill_source": "registry"},
    ]


def test_a_skill_a_mentioned_plugin_chose_is_not_called_by_name() -> None:
    skills = [SkillSummary(name="design:review", description="", prompt="")]

    assert skill_calls("check this", [("design:review", "body")], skills) == ()


def test_an_input_reports_its_plugin_mentions_then_its_skill_calls() -> None:
    mention = PluginMentionReport(
        input_kind="turn",
        mentioned=1,
        dropped=0,
        hinted=0,
        builtin=0,
        skills_loaded=0,
        message_id=None,
    )
    call = SkillCall(
        name="review", trigger="command", source=SkillSource.BUILTIN, skill_id=None
    )

    report = InputReport(plugin_mention=mention, skill_calls=(call, call))

    assert [name for name, _properties in report.events()] == [
        "agere.plugin_mention.resolved",
        "agere.skill.called",
        "agere.skill.called",
    ]
    assert InputReport().events() == []


def _local(name: str, trigger: Literal["command", "mention"]) -> SkillCall:
    return SkillCall(
        name=name, trigger=trigger, source=SkillSource.LOCAL, skill_id=None
    )


def test_a_rewritten_queued_message_reports_only_the_skills_it_adds() -> None:
    queued = QueuedSkillCalls()
    review, lint = _local("review", "command"), _local("lint", "mention")

    first = queued.added(InputReport(skill_calls=(review,)), item="q-1")
    merged = InputReport(skill_calls=(review, lint))
    rewrite = queued.added(merged, item="q-2", rewrites="q-1")
    again = queued.added(merged, item="q-2", rewrites="q-2")

    assert first.skill_calls == (review,)
    assert rewrite.skill_calls == (lint,)
    assert again.skill_calls == ()


def test_a_rewrite_follows_each_skill_by_name_however_the_text_runs_it() -> None:
    queued = QueuedSkillCalls()
    queued.added(InputReport(skill_calls=(_local("review", "command"),)), item="q-1")

    replaced = queued.added(
        InputReport(skill_calls=(_local("lint", "command"),)),
        item="q-1",
        rewrites="q-1",
    )
    edited = queued.added(
        InputReport(
            skill_calls=(_local("review", "mention"), _local("lint", "command"))
        ),
        item="q-1",
        rewrites="q-1",
    )

    assert replaced.skill_calls == (_local("lint", "command"),)
    assert edited.skill_calls == ()


def test_a_queued_message_without_an_item_id_keeps_its_calls() -> None:
    report = InputReport(skill_calls=(_local("review", "command"),))

    assert QueuedSkillCalls().added(report, item=None) == report
