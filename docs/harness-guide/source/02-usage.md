# 02 源码精读 · 写好了检查清单，为什么助手还不能改文件

[返回本章案例](../02-usage.md) · [全书目录](../README.md)

先用最短正文固定流程，依次写下读取旧值、定位键、核对差异。检查解析结果能否把技能名称与正文分开，再查目标工具由谁提供、是否被过滤。最后才去第 08 章判断这次调用能否执行。

1. [一份 Markdown 怎样变成技能](#node-1)
2. [从最小有效文档开始删字段](#node-2)
3. [从能力声明追到筛选条件](#node-3)

<a id="node-1"></a>

## 1. 一份 Markdown 怎样变成技能

试着把技能描述写成含冒号的句子。修复器需要区分正文延续和下一个键，否则很可能吞掉后续字段。给含特殊标点的描述显式加引号，更容易预测解析结果。

实现 · [`agere/core/skills/parser.py`](../../../agere/core/skills/parser.py#L24-L206) · 第 24–206 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class OpenAISkillPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    allow_implicit_invocation: bool | None = None
    products: list[str] = Field(default_factory=list)


class OpenAISkillMetadata(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    policy: OpenAISkillPolicy | None = None

    @property
    # 导读 · 隐式调用策略回答的是能否自动选中。
    # 导读 · 用户显式提及技能与解析文件是否成功是另外两个问题。
    def allows_implicit_invocation(self) -> bool:
        if self.policy is None or self.policy.allow_implicit_invocation is None:
            return True
        return self.policy.allow_implicit_invocation

    @property
    def has_unhandled_fields(self) -> bool:
        """Whether the file contains metadata Agere preserves but does not apply."""
        return bool(self.model_extra) or bool(
            self.policy is not None and self.policy.products
        )


class SkillParseError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


FM_BOUNDARY = re.compile(r"^-{3,}\s*$", re.MULTILINE)
_KEY_VALUE_LINE = re.compile(
    r"^(?P<key>[^:'\"]*[^\s:'\"]):(?P<gap>\s+)(?P<value>.*?)(?P<comment>\s+#.*)?$"
)
_COLON_SEPARATOR = re.compile(r":(\s|$)")
_COMMENT = re.compile(r"(^|\s)#")
_NON_PLAIN_VALUE_STARTS = ("'", '"', "|", ">", "!", "&", "*")


def _is_prose_continuation(line: str) -> bool:
    stripped = line.strip()
    return not (
        _COLON_SEPARATOR.search(stripped)
        or _COMMENT.search(stripped)
        or stripped.startswith("-")
    )


# 导读 · 遇到标点时先看修复分支的进入条件。
# 导读 · 它只处理特定形状，不能用来兜底任意损坏的 YAML。
def _quote_rejected_value(lines: list[str], error: yaml.YAMLError) -> list[str] | None:
    # Other harnesses accept prose like `description: Use when: X`, which strict YAML
    # rejects. Only quote the plain value the parser points at, never valid content.
    mark = error.problem_mark if isinstance(error, yaml.MarkedYAMLError) else None
    if mark is None or mark.line >= len(lines):
        return None
    match = _KEY_VALUE_LINE.match(lines[mark.line])
    if match is None or mark.column < match.start("value"):
        return None
    value = match["value"].rstrip()
    if value.startswith(_NON_PLAIN_VALUE_STARTS) or not _COLON_SEPARATOR.search(value):
        return None
    # A line inside a multi-line flow collection would swallow its brackets or comma.
    if (
        value.endswith(",")
        or value.count("[") != value.count("]")
        or value.count("{") != value.count("}")
    ):
        return None

    key = match["key"]
    owner_column = len(key) - len(key.lstrip(" -"))
    end = mark.line + 1
    while end < len(lines) and (
        not lines[end].strip()
        or len(lines[end]) - len(lines[end].lstrip(" ")) > owner_column
    ):
        end += 1
    while end > mark.line + 1 and not lines[end - 1].strip():
        end -= 1
    continuation = lines[mark.line + 1 : end]
    if continuation and (
        match["comment"] or not all(map(_is_prose_continuation, continuation))
    ):
        return None

    text = "\n".join([value, *(line.rstrip() for line in continuation)])
    quoted = "'" + text.replace("'", "''") + "'"
    repaired = f"{key}:{match['gap']}{quoted}{match['comment'] or ''}"
    return [*lines[: mark.line], *repaired.split("\n"), *lines[end:]]


# 导读 · 解析出标量也可能是合法 YAML，但这里需要能按键取值的映射。
def _load_frontmatter(yaml_content: str) -> Any:
    try:
        return yaml.safe_load(yaml_content)
    except yaml.YAMLError as e:
        original_error = e

    lines = yaml_content.replace("\r\n", "\n").split("\n")
    error: yaml.YAMLError = original_error
    while (lines := _quote_rejected_value(lines, error)) is not None:
        try:
            return yaml.safe_load("\n".join(lines))
        except yaml.YAMLError as e:
            error = e
    raise SkillParseError(
        f"Invalid YAML frontmatter: {original_error}"
    ) from original_error


# 导读 · 把边界、元数据、正文分别圈出。
# 导读 · 定位错误时保留原文件和报错位置，避免改正文掩盖头部问题。
def parse_skill_markdown(content: str) -> tuple[dict[str, Any], str]:
    content = content.lstrip("\ufeff")
    splits = FM_BOUNDARY.split(content, 2)
    if len(splits) < 3 or splits[0].strip():  # noqa: PLR2004
        raise SkillParseError(
            "Missing or invalid YAML frontmatter (metadata section must start and end with ---)"
        )

    yaml_content = splits[1]
    markdown_body = splits[2]

    frontmatter = _load_frontmatter(yaml_content)

    if frontmatter is None:
        frontmatter = {}

    if not isinstance(frontmatter, dict):
        raise SkillParseError("YAML frontmatter must be a mapping/dictionary")

    return frontmatter, markdown_body


def openai_skill_metadata_path(skill_path: Path) -> Path:
    return (
        skill_path.parent
        / _OPENAI_SKILL_METADATA_DIRNAME
        / OPENAI_SKILL_METADATA_FILENAME
    )


def load_openai_skill_metadata(
    skill_path: Path, *, root: Path | None = None
) -> OpenAISkillMetadata | None:
    """Load one skill's optional OpenAI metadata.

    Local skills, native plugins, and compatibility adapters call this at their
    separate ingestion boundaries because each owns a different diagnostic type.
    Filename resolution, parsing, and optional plugin-root containment stay here.
    """
    metadata_path = openai_skill_metadata_path(skill_path)
    if not metadata_path.is_file():
        return None
    try:
        resolved_metadata_path = metadata_path.resolve(strict=True)
        if root is not None and not resolved_metadata_path.is_relative_to(
            root.resolve()
        ):
            raise SkillParseError(
                f"{_OPENAI_SKILL_METADATA_LABEL} must resolve inside the plugin root"
            )
        content = read_safe(resolved_metadata_path, raise_on_error=True).text
    except OSError as e:
        raise SkillParseError(f"Cannot read {_OPENAI_SKILL_METADATA_LABEL}: {e}") from e
    return parse_openai_skill_metadata(content)


def parse_openai_skill_metadata(content: str) -> OpenAISkillMetadata:
    try:
        metadata = yaml.safe_load(content)
    except yaml.YAMLError as e:
        raise SkillParseError(f"Invalid {_OPENAI_SKILL_METADATA_LABEL}: {e}") from e

    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise SkillParseError(
            f"{_OPENAI_SKILL_METADATA_LABEL} must be a mapping/dictionary"
        )

    try:
        return OpenAISkillMetadata.model_validate(metadata)
    except ValidationError as e:
        raise SkillParseError(f"Invalid {_OPENAI_SKILL_METADATA_LABEL}: {e}") from e
````

</details>

<a id="node-2"></a>

## 2. 从最小有效文档开始删字段

先找最小成功输入，再逐个删掉开头、结尾和字段。异常出现在哪一步，比最终报错更有帮助。比如缺结尾时，先补边界，再处理里面的字段。

测试 · [`tests/skills/test_parser.py`](../../../tests/skills/test_parser.py#L13-L252) · 第 13–252 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class TestParseSkillMarkdown:
    # 导读 · 对照输入和返回值，标明哪些来自头部、哪些属于真正交给助手的说明。
    def test_parses_valid_frontmatter(self) -> None:
        content = """---
name: test-skill
description: A test skill
---

## Body content here
"""
        frontmatter, body = parse_skill_markdown(content)

        assert frontmatter["name"] == "test-skill"
        assert frontmatter["description"] == "A test skill"
        assert "## Body content here" in body

    def test_parses_frontmatter_with_all_fields(self) -> None:
        content = """---
name: full-skill
description: A skill with all fields
license: MIT
compatibility: Requires git
metadata:
  author: Test Author
  version: "1.0"
allowed-tools: bash read
---

Instructions here.
"""
        frontmatter, body = parse_skill_markdown(content)

        assert frontmatter["name"] == "full-skill"
        assert frontmatter["description"] == "A skill with all fields"
        assert frontmatter["license"] == "MIT"
        assert frontmatter["compatibility"] == "Requires git"
        assert frontmatter["metadata"]["author"] == "Test Author"
        assert frontmatter["metadata"]["version"] == "1.0"
        assert frontmatter["allowed-tools"] == "bash read"
        assert "Instructions here." in body

    # 导读 · 文件一开始没有分隔线，解析器连元数据的起点都找不到。
    def test_raises_error_for_missing_frontmatter(self) -> None:
        content = "Just markdown content without frontmatter"

        with pytest.raises(SkillParseError) as exc_info:
            parse_skill_markdown(content)

        assert "Missing or invalid YAML frontmatter" in str(exc_info.value)

    # 导读 · 已经找到起点却找不到终点，继续追加正文不会补齐结构。
    def test_raises_error_for_unclosed_frontmatter(self) -> None:
        content = """---
name: incomplete
description: Missing closing delimiter
"""

        with pytest.raises(SkillParseError) as exc_info:
            parse_skill_markdown(content)

        assert "Missing or invalid YAML frontmatter" in str(exc_info.value)

    # 导读 · 继续按异常断言区分格式错误与缺字段，修复时一次只动一个位置。
    def test_raises_error_for_invalid_yaml(self) -> None:
        content = """---
name: [invalid yaml
description: broken
---

Body here.
"""

        with pytest.raises(SkillParseError) as exc_info:
            parse_skill_markdown(content)

        assert "Invalid YAML frontmatter" in str(exc_info.value)

    def test_accepts_unquoted_colon_in_value(self) -> None:
        content = """---
name: load-test-definitions
description: Load this skill: - when the user wants to read test definitions
---
"""
        frontmatter, _ = parse_skill_markdown(content)

        assert frontmatter["name"] == "load-test-definitions"
        assert (
            frontmatter["description"]
            == "Load this skill: - when the user wants to read test definitions"
        )

    @pytest.mark.parametrize(
        ("description_yaml", "expected"),
        [
            ("description: Don't use: for this # note\n", "Don't use: for this"),
            ("description: Use this skill when:\n", "Use this skill when:"),
            (
                "description: Use when: X\n  and more text\n",
                "Use when: X and more text",
            ),
            ("description: [WIP] Use when: X\n", "[WIP] Use when: X"),
            ("name: a: b\ndescription: Use when: X\n", "Use when: X"),
            (
                "description: Use when: X\n  and more\nname: a: b\n",
                "Use when: X and more",
            ),
        ],
    )
    def test_repairs_colon_values(self, description_yaml: str, expected: str) -> None:
        frontmatter, _ = parse_skill_markdown(f"---\n{description_yaml}---\n")

        assert frontmatter["description"] == expected

    def test_repairs_colon_value_of_nested_key(self) -> None:
        content = """---
metadata:
  short-description: Use when: X
  author: me
---
"""
        frontmatter, _ = parse_skill_markdown(content)

        assert frontmatter["metadata"] == {
            "short-description": "Use when: X",
            "author": "me",
        }

    @pytest.mark.parametrize(
        "other_field",
        [
            "notes: |\n  Step: one\n  Step: two\n",
            "examples:\n  - |\n    run: a: b\n",
            "steps:\n  - >-\n    step: do: this\n",
            "notes: !!str |\n  k: v: w\n",
            "notes: &a |\n  k: v: w\n",
            "notes:\n  |\n  k: v: w\n",
            'notes: "first line\n  second: a: b\n  end"\n',
            "notes: 'first line\n  second: a: b'\n",
            "meta: {a: 1,\n  b: 2}\n",
            "items:\n  - a: Use\n    b: y\n",
            'notes: "first\nsecond: a: b\nend"\n',
            'meta: {a: "x: y",\nb: c}\n',
            "notes:\n  # c\n  |\n  k: v: w\n",
        ],
    )
    @pytest.mark.parametrize("description_first", [True, False])
    def test_repair_leaves_other_valid_fields_untouched(
        self, other_field: str, description_first: bool
    ) -> None:
        def frontmatter_with(description: str) -> str:
            if description_first:
                return f"{description}\n{other_field}"
            return f"{other_field}{description}\n"

        frontmatter, _ = parse_skill_markdown(
            f"---\n{frontmatter_with('description: Use when: X')}---\n"
        )

        assert frontmatter == yaml.safe_load(
            frontmatter_with("description: 'Use when: X'")
        )

    @pytest.mark.parametrize(
        "frontmatter_yaml",
        [
            "description: &d Use when: X\n",
            "description: Use this skill\n  when: X happens\n",
            "description: Does stuff\n  allowed-tools: Read, Grep\n",
            "description: Use when: X\n  allowed-tools: Read\n",
            "description: Use when: X\n  steps:\n    - a\n",
            "description: Use when: X # note\n  more text\n",
            "meta: {\n  b: z,\n  a: x: y,\n}\n",
            "tags: [\n  a,\n  b: c: d,\n]\n",
        ],
    )
    def test_does_not_repair_ambiguous_values(self, frontmatter_yaml: str) -> None:
        with pytest.raises(SkillParseError) as exc_info:
            parse_skill_markdown(f"---\n{frontmatter_yaml}---\n")

        assert "Invalid YAML frontmatter" in str(exc_info.value)

    def test_reports_original_error_when_repair_does_not_help(self) -> None:
        content = """---
name: [invalid yaml
description: Use when: tests fail
---
"""

        with pytest.raises(SkillParseError) as exc_info:
            parse_skill_markdown(content)

        assert "Invalid YAML frontmatter" in str(exc_info.value)
        assert "line 2" in str(exc_info.value)

    def test_raises_error_for_non_dict_frontmatter(self) -> None:
        content = """---
- item1
- item2
---

Body here.
"""

        with pytest.raises(SkillParseError) as exc_info:
            parse_skill_markdown(content)

        assert "must be a mapping" in str(exc_info.value)

    def test_handles_empty_frontmatter(self) -> None:
        content = """---
---

Body content.
"""
        frontmatter, body = parse_skill_markdown(content)

        assert frontmatter == {}
        assert "Body content." in body

    def test_handles_frontmatter_with_no_body(self) -> None:
        content = """---
name: minimal
description: No body
---
"""
        frontmatter, body = parse_skill_markdown(content)

        assert frontmatter["name"] == "minimal"
        assert body.strip() == ""


class TestParseOpenAISkillMetadata:
    def test_accepts_upstream_product_policy(self) -> None:
        metadata = parse_openai_skill_metadata("policy:\n  products:\n    - chatgpt\n")

        assert metadata.policy is not None
        assert metadata.policy.products == ["chatgpt"]
        assert metadata.has_unhandled_fields is True

    def test_rejects_unknown_policy_field(self) -> None:
        with pytest.raises(SkillParseError) as exc_info:
            parse_openai_skill_metadata("policy:\n  allow_implicit_invocaton: false\n")

        assert "allow_implicit_invocaton" in str(exc_info.value)
````

</details>

<a id="node-3"></a>

## 3. 从能力声明追到筛选条件

假设 enabled 只选中 A，disabled 同时列出 A。A 通过第一步却在第二步被拦下，B 在第一步就被拦下。最终两者都不出现。这个例子只解释走该过滤函数的工具。

实现 · [`agere/app_server/_provided_tools.py`](../../../agere/app_server/_provided_tools.py#L326-L665) · 第 326–665 行

<details>
<summary>展开带中文注释的源码</summary>

````python
# 导读 · 这是应用服务器提供的工具分组。
# 导读 · 找不到文件编辑工具时也要查 Runtime，不能把局部分组当作完整目录。
def agere_tool_groups(  # noqa: PLR0913 - independent optional client capabilities
    available_tools: Container[str],
    *,
    enabled_tools: Sequence[str] = (),
    disabled_tools: Sequence[str] = (),
    session_spawn: Sequence[SpawnModel] | None = None,
    session_peers: bool = False,
    session_peer_restore: bool = False,
    session_peer_rename: bool = False,
    goals: bool = False,
    session_peer_mark_seen: bool = False,
    session_peer_pin: bool = False,
    enter_worktree: bool = False,
    compact_context: bool = False,
    projects: bool = False,
    pull_request_tools: bool = False,
    cron: bool = True,
    web_fetch: bool = False,
    web_search: bool = False,
) -> list[RustToolGroupDefinition]:
    # Todo follows the legacy roster, so a tool switched off in config stays off here
    # too. The scratchpad has no catalogue entry to be filtered out of, so it reads
    # the same globs itself rather than escaping tool filtering entirely.
    tools: list[RustProvidedToolDefinition] = []
    if TODO_TOOL_NAME in available_tools:
        tools.append(
            RustProvidedToolDefinition(
                name=TODO_TOOL_NAME,
                description=Todo.get_full_description(),
                input_schema=TodoArgs.model_json_schema(),
                output_schema=TodoResult.model_json_schema(),
                # Programmatic too: a `run_typescript` program is one tool call, so a
                # direct-only tool leaves the list frozen until the program returns.
                exposure="direct_and_programmatic",
            )
        )
    if _passes_tool_filters(
        SCRATCHPAD_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    ):
        tools.append(
            RustProvidedToolDefinition(
                name=SCRATCHPAD_TOOL_NAME,
                description=SCRATCHPAD_TOOL_DESCRIPTION,
                input_schema=ScratchpadArgs.model_json_schema(),
                output_schema=ScratchpadResult.model_json_schema(),
                exposure="direct",
            )
        )
    if cron and _passes_tool_filters(
        CRON_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    ):
        tools.append(
            RustProvidedToolDefinition(
                name=CRON_TOOL_NAME,
                description=CRON_TOOL_DESCRIPTION,
                input_schema=cron_input_schema(),
                output_schema=CronResult.model_json_schema(),
                exposure="direct",
            )
        )
    tools.extend(
        _web_fetch_tools(
            offered=web_fetch,
            available_tools=available_tools,
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
        )
    )
    if session_spawn is not None and start_session_offered(
        enabled_tools=enabled_tools, disabled_tools=disabled_tools
    ):
        tools.append(
            RustProvidedToolDefinition(
                name=START_SESSION_TOOL_NAME,
                description=START_SESSION_TOOL_DESCRIPTION,
                input_schema=start_session_input_schema(session_spawn),
                output_schema=StartSessionResult.model_json_schema(),
                exposure="direct",
            )
        )
    if enter_worktree and enter_worktree_offered(
        enabled_tools=enabled_tools, disabled_tools=disabled_tools
    ):
        tools.append(
            RustProvidedToolDefinition(
                name=ENTER_WORKTREE_TOOL_NAME,
                description=ENTER_WORKTREE_TOOL_DESCRIPTION,
                input_schema=EnterWorktreeArgs.model_json_schema(),
                output_schema=EnterWorktreeResult.model_json_schema(),
                exposure="direct",
            )
        )
    tools.extend(
        _compact_context_tools(
            offered=compact_context,
            enabled_tools=enabled_tools,
            disabled_tools=disabled_tools,
        )
    )
    if projects:
        tools.extend(
            _project_tools(enabled_tools=enabled_tools, disabled_tools=disabled_tools)
        )
    if pull_request_tools:
        tools.extend(
            RustProvidedToolDefinition(
                name=name,
                description=description,
                input_schema=args.model_json_schema(),
                output_schema=result.model_json_schema(),
                exposure="direct",
            )
            for name, description, args, result in (
                (
                    SET_PR_AUTO_FIX_TOOL_NAME,
                    SET_PR_AUTO_FIX_TOOL_DESCRIPTION,
                    SetPrAutoFixArgs,
                    SetPrAutoFixResult,
                ),
                (
                    SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME,
                    SET_PR_ARCHIVE_ON_MERGE_TOOL_DESCRIPTION,
                    SetPrArchiveOnMergeArgs,
                    SetPrArchiveOnMergeResult,
                ),
                (
                    SET_PR_AUTO_MERGE_TOOL_NAME,
                    SET_PR_AUTO_MERGE_TOOL_DESCRIPTION,
                    SetPrAutoMergeArgs,
                    SetPrAutoMergeResult,
                ),
            )
            if _passes_tool_filters(
                name, enabled=enabled_tools, disabled=disabled_tools
            )
        )
    if session_peers:
        for name, description, args, result in (
            (
                LIST_SESSIONS_TOOL_NAME,
                LIST_SESSIONS_TOOL_DESCRIPTION,
                ListSessionsArgs,
                SessionPeerListResponse,
            ),
            (
                READ_SESSION_TOOL_NAME,
                READ_SESSION_TOOL_DESCRIPTION,
                ReadSessionArgs,
                SessionPeerReadResponse,
            ),
            (
                SEND_TO_SESSION_TOOL_NAME,
                SEND_TO_SESSION_TOOL_DESCRIPTION,
                SendToSessionArgs,
                SessionPeerSendResponse,
            ),
            (
                REQUEST_ANSWER_TOOL_NAME,
                REQUEST_ANSWER_TOOL_DESCRIPTION,
                RequestAnswerArgs,
                RequestAnswerResult,
            ),
            (
                ARCHIVE_SESSIONS_TOOL_NAME,
                ARCHIVE_SESSIONS_TOOL_DESCRIPTION,
                ArchiveSessionsArgs,
                ArchiveSessionsResult,
            ),
            (
                RESTORE_SESSIONS_TOOL_NAME,
                RESTORE_SESSIONS_TOOL_DESCRIPTION,
                RestoreSessionsArgs,
                SessionPeerRestoreResponse,
            ),
            (
                RENAME_SESSION_TOOL_NAME,
                RENAME_SESSION_TOOL_DESCRIPTION,
                RenameSessionArgs,
                SessionPeerRenameResponse,
            ),
            (
                MARK_SESSIONS_SEEN_TOOL_NAME,
                MARK_SESSIONS_SEEN_TOOL_DESCRIPTION,
                MarkSessionsSeenArgs,
                SessionPeerMarkSeenResponse,
            ),
            (
                PIN_SESSIONS_TOOL_NAME,
                PIN_SESSIONS_TOOL_DESCRIPTION,
                PinSessionsArgs,
                SessionPeerPinResponse,
            ),
        ):
            if not {
                RENAME_SESSION_TOOL_NAME: session_peer_rename,
                RESTORE_SESSIONS_TOOL_NAME: session_peer_restore,
                MARK_SESSIONS_SEEN_TOOL_NAME: session_peer_mark_seen,
                PIN_SESSIONS_TOOL_NAME: session_peer_pin,
            }.get(name, True):
                continue
            if _passes_tool_filters(
                name, enabled=enabled_tools, disabled=disabled_tools
            ):
                tools.append(
                    RustProvidedToolDefinition(
                        name=name,
                        description=description,
                        input_schema=args.model_json_schema(),
                        output_schema=result.model_json_schema(by_alias=False),
                        # A program can filter sessions on any field; what acts
                        # on them stays a direct call, honoring per-tool policy.
                        exposure="direct_and_programmatic"
                        if name in _PEER_READ_TOOL_NAMES
                        else "direct",
                    )
                )
    if goals:
        for name, description, args in (
            (GET_GOAL_TOOL_NAME, GET_GOAL_TOOL_DESCRIPTION, GetGoalArgs),
            (CREATE_GOAL_TOOL_NAME, CREATE_GOAL_TOOL_DESCRIPTION, CreateGoalArgs),
            (UPDATE_GOAL_TOOL_NAME, UPDATE_GOAL_TOOL_DESCRIPTION, UpdateGoalArgs),
        ):
            if not _passes_tool_filters(
                name, enabled=enabled_tools, disabled=disabled_tools
            ):
                continue
            tools.append(
                RustProvidedToolDefinition(
                    name=name,
                    description=description,
                    input_schema=args.model_json_schema(),
                    output_schema=GoalToolResult.model_json_schema(by_alias=False),
                    exposure="direct",
                )
            )
    if not tools:
        return []

    return [
        RustToolGroupDefinition(
            name=AGERE_TOOL_GROUP, description="Agere's own tools.", tools=tools
        )
    ]


# 导读 · 将项目工具的参数声明与运行逻辑分开读。
# 导读 · 模型拿到参数说明时，项目尚未因此改变。
def _project_tools(
    *, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> list[RustProvidedToolDefinition]:
    return [
        RustProvidedToolDefinition(
            name=name,
            description=description,
            input_schema=args.model_json_schema(),
            output_schema=result.model_json_schema(),
            exposure="direct",
        )
        for name, description, args, result in (
            (
                LIST_PROJECTS_TOOL_NAME,
                LIST_PROJECTS_TOOL_DESCRIPTION,
                ListProjectsArgs,
                ListProjectsResult,
            ),
            (
                MOVE_TO_PROJECT_TOOL_NAME,
                MOVE_TO_PROJECT_TOOL_DESCRIPTION,
                MoveToProjectArgs,
                MoveToProjectResult,
            ),
        )
        if _passes_tool_filters(name, enabled=enabled_tools, disabled=disabled_tools)
    ]


# 导读 · 网络工具另有组装入口。
# 导读 · 比较两个分组的依赖，判断某项能力消失时应检查哪个开关。
def _web_fetch_tools(
    *,
    offered: bool,
    available_tools: Container[str],
    enabled_tools: Sequence[str],
    disabled_tools: Sequence[str],
) -> list[RustProvidedToolDefinition]:
    if (
        not offered
        or WEB_FETCH_TOOL_NAME not in available_tools
        or not _passes_tool_filters(
            WEB_FETCH_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
        )
    ):
        return []
    return [
        RustProvidedToolDefinition(
            name=WEB_FETCH_TOOL_NAME,
            description=WEB_FETCH_TOOL_DESCRIPTION,
            input_schema=WebFetchArgs.model_json_schema(),
            output_schema=WebFetchResult.model_json_schema(),
            exposure="direct",
        )
    ]


def _compact_context_tools(
    *, offered: bool, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> list[RustProvidedToolDefinition]:
    if not offered or not _passes_tool_filters(
        COMPACT_CONTEXT_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    ):
        return []
    return [
        RustProvidedToolDefinition(
            name=COMPACT_CONTEXT_TOOL_NAME,
            description=COMPACT_CONTEXT_TOOL_DESCRIPTION,
            input_schema=CompactContextArgs.model_json_schema(),
            output_schema=CompactContextResult.model_json_schema(),
            exposure="direct",
        )
    ]


# 导读 · 选一个工作区相关的工具做对照，先看它是否具备被提供的条件。
def enter_worktree_offered(
    *, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> bool:
    return _passes_tool_filters(
        ENTER_WORKTREE_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    )


def start_session_offered(
    *, enabled_tools: Sequence[str], disabled_tools: Sequence[str]
) -> bool:
    return _passes_tool_filters(
        START_SESSION_TOOL_NAME, enabled=enabled_tools, disabled=disabled_tools
    )


# 导读 · enabled 非空时先过白名单，再过禁用列表。
# 导读 · 两边都命中仍会被挡下，空白名单则跳过第一关。
def _passes_tool_filters(
    name: str, *, enabled: Sequence[str], disabled: Sequence[str]
) -> bool:
    if enabled and not name_matches(name, list(enabled)):
        return False
    return not (disabled and name_matches(name, list(disabled)))
````

</details>

## 回到案例

保留正文，把头部的结束分隔线拿掉。解析失败发生在工具执行之前。恢复分隔线后，即使技能能读出来，也要独立核对工具目录。

[回到第 02 章](../02-usage.md)
