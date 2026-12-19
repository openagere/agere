# 12 源码精读 · 让只读复核员检查差异，它能顺手修一下吗

[返回本章案例](../12-extensions.md) · [全书目录](../README.md)

先把清单放在技能里。若还要在生命周期节点运行命令，检查钩子声明。若确实需要独立会话复核，再分别写出会话规则与代理规则的判定，合并后才决定能否继续。等待结果与授予权限彼此独立。

1. [先判断是否真的需要子代理](#node-1)
2. [手算两侧权限的交集](#node-2)
3. [父会话怎样等到复核结束](#node-3)
4. [用权限矩阵检查复核员](#node-4)

<a id="node-1"></a>

## 1. 先判断是否真的需要子代理

团队写下“先看差异”可以用技能表达。若要在具体节点运行检查程序，就得描述什么事件触发、运行什么命令、匹配什么目标。这里只能验证声明，执行效果需要另查运行记录。

实现 · [`agere/core/hooks/models.py`](../../../agere/core/hooks/models.py#L14-L183) · 第 14–183 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class HookMessageSeverity(StrEnum):
    OK = auto()
    WARNING = auto()
    ERROR = auto()


# 导读 · 按触发时机找钩子。
# 导读 · 若只是提醒遵守步骤，先考虑技能正文能否满足需求。
class HookType(StrEnum):
    POST_AGENT = auto()
    PRE_TOOL = auto()
    POST_TOOL = auto()
    PRE_AGENT = auto()
    NOTIFICATION = auto()
    SESSION_START = auto()
    SESSION_END = auto()
    PRE_LLM = auto()
    POST_LLM = auto()


# Where a failing hook may block instead of letting things through.
STRICT_HOOK_TYPES = frozenset({
    HookType.PRE_TOOL,
    HookType.POST_TOOL,
    HookType.PRE_AGENT,
    HookType.PRE_LLM,
    HookType.POST_LLM,
})

# Hooks the app server fires itself, outside the engine's turn.
HOST_HOOK_TYPES = frozenset({
    HookType.NOTIFICATION,
    HookType.SESSION_START,
    HookType.SESSION_END,
})


class HookSource(StrEnum):
    HOST = auto()
    PROJECT = auto()
    PROJECT_PLUGIN = auto()
    GLOBAL = auto()
    GLOBAL_PLUGIN = auto()
    CLIENT = auto()


class HookVisibility(StrEnum):
    PUBLIC = auto()
    PRIVATE = auto()


class HookProtocol(StrEnum):
    AGERE = auto()
    CLAUDE_CODE = auto()
    KIMI_CODE = auto()


_DEFAULT_HOOK_TIMEOUT = 60.0


# --- Declarative hook config (TOML on disk) ---


# 导读 · 逐个核对命令、匹配条件和默认项。
# 导读 · 一个配置对象描述的是触发条件和行为。
class HookConfig(BaseModel):
    name: str
    type: HookType
    command: str
    match: str | None = None
    timeout: float | None = None
    strict: bool = False
    description: str | None = None

    @field_validator("command")
    @classmethod
    # 导读 · 只包含空白的命令没有可执行内容。
    # 导读 · 再比较未填写匹配项与显式填写空白值。
    def command_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("command must not be empty")
        return v

    @field_validator("match")
    @classmethod
    def match_not_blank(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("match must not be empty")
        return v

    @model_validator(mode="after")
    def _apply_defaults_and_constraints(self) -> Self:
        if self.strict and self.type not in STRICT_HOOK_TYPES:
            allowed = " / ".join(sorted(STRICT_HOOK_TYPES))
            raise ValueError(f"strict is only valid for {allowed} hooks")
        if self.timeout is None:
            self.timeout = _DEFAULT_HOOK_TIMEOUT
        return self


# 导读 · 进入运行时定义后还有来源与约束需要验证。
# 导读 · 解析成功不足以证明钩子已经运行。
class RuntimeHookDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    config: HookConfig
    source: HookSource
    order: int = 0
    cwd: Path | None = None
    environment: dict[str, str] = Field(default_factory=dict)
    visibility: HookVisibility = HookVisibility.PUBLIC
    protocol: HookProtocol = HookProtocol.AGERE
    plugin_name: str | None = None
    declared_name: str | None = None
    config_file: Path | None = None

    @model_validator(mode="after")
    def validate_plugin_source(self) -> Self:
        is_plugin = self.source in {HookSource.PROJECT_PLUGIN, HookSource.GLOBAL_PLUGIN}
        if is_plugin and self.plugin_name is None:
            raise ValueError("plugin hook definitions require plugin_name")
        if not is_plugin and self.plugin_name is not None:
            raise ValueError("non-plugin hook definitions cannot set plugin_name")
        return self


class HookConfigIssue(BaseModel):
    file: Path
    message: str


class HookConfigResult(BaseModel):
    hooks: list[HookConfig]
    issues: list[HookConfigIssue]
    runtime_hooks: list[RuntimeHookDefinition] = Field(default_factory=list)


# --- Subprocess execution ---


# --- Structured stdout response (exit 0 + JSON) ---


# --- Decision values (consumed by the agent loop) ---


# --- Transcript / UI events (BaseEvent) ---


class HookEvent(BaseEvent):
    pass


class HookRunStartEvent(HookEvent):
    scope: HookType = HookType.POST_AGENT
    tool_name: str | None = None
    tool_call_id: str | None = None


class HookRunEndEvent(HookEvent):
    scope: HookType = HookType.POST_AGENT
    tool_call_id: str | None = None


# scope / tool_call_id let consumers route events when concurrent tool-call
# chains interleave on the wire.
class HookStartEvent(HookEvent):
    hook_name: str
    scope: HookType = HookType.POST_AGENT
    tool_call_id: str | None = None


class HookEndEvent(HookEvent):
    hook_name: str
    status: HookMessageSeverity
    content: str | None = None
    scope: HookType = HookType.POST_AGENT
    tool_call_id: str | None = None
````

</details>

<a id="node-2"></a>

## 2. 手算两侧权限的交集

手算时先排除含 deny 的组合，再看只有一边 ask 的组合。最后剩下双方都 ask，此时除了决定本身还要比较覆盖范围。单纯对三个词排序会丢失这一层信息。

实现 · [`agere/app_server/_subagent_permissions.py`](../../../agere/app_server/_subagent_permissions.py#L38-L186) · 第 38–186 行

<details>
<summary>展开带中文注释的源码</summary>

````python
# 导读 · 先算三个样本。
# 导读 · 拒绝与允许得到拒绝，询问与允许得到询问，两份询问进入范围合并。
def narrower(
    session: PermissionOutcome, profile: PermissionOutcome
) -> PermissionOutcome:
    """The stricter of two answers about one call.

    A refusal beats a prompt and a prompt beats a pass. Two prompts become one
    asking for both scopes, so the user's answer covers both sides. A prompt for
    the whole tool already covers any scope, so it is kept as is.
    """
    match session.decision, profile.decision:
        case ("deny", _) | ("ask", "allow"):
            return session
        case (_, "deny") | ("allow", _):
            return profile
        case _:
            return _both_prompts(session, profile)


# 导读 · 若一边已经询问整个工具，它覆盖更窄的范围。
# 导读 · 否则继续追踪具体权限的合并。
def _both_prompts(
    session: PermissionOutcome, profile: PermissionOutcome
) -> PermissionOutcome:
    if not session.required_permissions:
        return session
    if not profile.required_permissions:
        return profile
    extra = tuple(
        required
        for required in profile.required_permissions
        if required not in session.required_permissions
    )
    return replace(
        session, required_permissions=(*session.required_permissions, *extra)
    )


class SubagentPermissions:
    """Builds the per-call resolver each declared subagent profile runs under."""

    def __init__(
        self,
        session: UnifiedPermissionResolver,
        config: ConfigOrchestrator[AgereConfigSchema],
        tools_for: ToolsFactory,
        cwd: Callable[[], Path] | None = None,
        web_fetch_source_of: Callable[
            [str | None], Literal["local", "connector", "off"]
        ]
        | None = None,
    ) -> None:
        self._session = session
        self._config = config
        self._tools_for = tools_for
        self._cwd = cwd
        self._web_fetch_source_of = web_fetch_source_of

    # 导读 · 先确认读到哪一份代理配置，再跟踪返回的解析器。
    # 导读 · 选错代理会让正确的规则产生意外结果。
    def resolver_for(
        self, overrides: Mapping[str, Any], *, session_id: str | None = None
    ) -> PermissionResolver:
        # Built on the first call rather than here: every bind resolves every
        # declared profile, and most of them never spawn a child. Rebuilt once
        # the session's configuration is replaced (a reload, a config write) or
        # the session moves to another directory, so a running child's next
        # call follows the rules and the workdir the session now has.
        built_from: tuple[AgereConfigSchema, Path | None] | None = None
        profile: UnifiedPermissionResolver | None = None
        lock = asyncio.Lock()

        async def resolve(
            builtin: str, arguments: Mapping[str, Any]
        ) -> PermissionOutcome:
            nonlocal built_from, profile
            source = (
                self._web_fetch_source_of(session_id)
                if self._web_fetch_source_of is not None
                else None
            )
            session_resolver = (
                self._session.with_web_fetch_source(source)
                if source is not None
                else self._session
            )
            if session_id is not None:
                session_resolver = session_resolver.for_session(session_id)
            token = _SCOPED_CLIENT_PREFLIGHT_CACHE.set({})
            try:
                outcome = await session_resolver.resolve(builtin, arguments)
                if outcome.decision == "deny":
                    return outcome
                async with lock:
                    current = (
                        self._config.config,
                        None if self._cwd is None else self._cwd(),
                    )
                    if (
                        profile is None
                        or built_from is None
                        or built_from[0] is not current[0]
                        or built_from[1] != current[1]
                    ):
                        profile = await asyncio.to_thread(self._profile, overrides)
                        built_from = current
                scoped_profile = (
                    profile.with_web_fetch_source(source)
                    if source is not None
                    else profile
                )
                if session_id is not None:
                    scoped_profile = scoped_profile.for_session(session_id)
                return narrower(
                    outcome, await scoped_profile.resolve(builtin, arguments)
                )
            finally:
                _SCOPED_CLIENT_PREFLIGHT_CACHE.reset(token)

        return resolve

    def _profile(self, overrides: Mapping[str, Any]) -> UnifiedPermissionResolver:
        config = self._config.copy()
        apply_profile_overrides(config, dict(overrides))
        # An "always" rule written to the config files by hand, through Settings
        # or by another session reaches the profile at once, as the session.
        live = PermissionConfig(config)
        return self._session.under(self._tools_for(lambda: live.config), config, live)


# 导读 · 检查权限上界在哪一步参与。
# 导读 · 单看代理配置里允许了什么，无法推断最终回答。
def within_ceiling(
    agent_type: str, ceiling: Mapping[Any, str], resolver: PermissionResolver
) -> PermissionResolver:
    """``resolver``, refusing first a builtin the profile's tool ceiling denies:
    one its ``enabled_tools`` or ``disabled_tools`` leave out, or one it sets
    to ``never``.

    A local child's tool modes are narrowed to the ceiling. A target
    subagent's calls reach the app server's approval gate instead, which asks
    this resolver.
    """

    async def resolve(builtin: str, arguments: Mapping[str, Any]) -> PermissionOutcome:
        if ceiling.get(builtin) == "deny":
            return PermissionOutcome(
                decision="deny",
                reason=f"Tool '{builtin}' is not available to agent '{agent_type}'",
            )
        return await resolver(builtin, dict(arguments))

    return resolve


__all__ = ["SubagentPermissions", "narrower", "within_ceiling"]
````

</details>

<a id="node-3"></a>

## 3. 父会话怎样等到复核结束

等待复核员时，父侧需要观察子会话是否结束。某次读取异常只说明当前观察失败。若把它直接等同于复核通过，用户就会得到未经检查的结论。

实现 · [`agere/app_server/_session_api_subagents.py`](../../../agere/app_server/_session_api_subagents.py#L147-L488) · 第 147–488 行

<details>
<summary>展开带中文注释的源码</summary>

````python
class SessionApiSubagents:
    """The waits, stops and reads of one root Session's subagents."""

    def __init__(
        self,
        transport: SubagentsTransport,
        root_session_id: str,
        *,
        refusals: RefusalTranslation,
    ) -> None:
        self._transport = transport
        self._root_id = root_session_id
        self._refusals = refusals
        # Last read error logged per subagent, so a persistent failure is
        # warned once per distinct error across retries and wait slices.
        self._logged_read_errors: dict[str, str] = {}
        # Last list error logged, so repeated list failures during a wait do
        # not flood the logs.
        self._logged_list_error: str | None = None

    # 导读 · 先记录要等哪些子会话以及等待条件。
    # 导读 · 等待结束时逐个核对结果。
    async def wait(self, timeout_ms: int) -> SessionSubagentsWaitResponse:
        """Wait up to ``timeout_ms`` until no subagent has a Turn running.

        Starts no Turn of the root's: a subagent's late result stays queued for
        it. Each round follows every running Turn to its end for up to
        ``RELIST_SECONDS`` and retries only unread subagents on an exponential
        backoff up to ``RELIST_SECONDS``, then lists the subagents again so a
        Turn started meanwhile is waited for too. A subagent that cannot be
        read, or a failed ``subagents/list``, counts as not yet settled and is
        retried with backoff until the deadline. ``running`` names the
        subagents found running by the last successful listing when the time
        ran out.
        """
        found: list[_RunningSubagent | _UnreadSubagent] = []
        unread_delays: dict[str, float] = {}
        list_delay = STREAM_RETRY_SECONDS
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                while True:
                    try:
                        current = await self._running()
                    except Exception as exc:
                        self._record_list_error(exc)
                        await asyncio.sleep(list_delay)
                        list_delay = min(list_delay * 2, RELIST_SECONDS)
                        continue
                    self._logged_list_error = None
                    list_delay = STREAM_RETRY_SECONDS
                    found = current
                    if not found:
                        return SessionSubagentsWaitResponse(settled=True)
                    await self._until_ended(found, unread_delays)
        except TimeoutError:
            return SessionSubagentsWaitResponse(
                settled=False, running=[subagent.ref() for subagent in found]
            )

    # 导读 · 中断走独立入口。
    # 导读 · 父侧不再等待与子侧停止工作是不同操作。
    async def interrupt(self, reason: str) -> SessionSubagentsInterruptResponse:
        """Interrupt the running Turn of each subagent, with ``reason``.

        One result per subagent found running, in name order; a subagent that
        cannot be read is reported failed, as it may still run. Does not wait
        for the subagents to settle.
        """
        found = await self._running()
        results = await asyncio.gather(
            *(self._interrupt(subagent, reason) for subagent in found)
        )
        return SessionSubagentsInterruptResponse(results=list(results))

    async def statuses(self) -> dict[str, SubagentRunStatus]:
        """Each listed subagent's status, by Session ID, as its Session reads.

        Running while a Turn is active, closed once its Session ended, else how
        its last Turn ended. A subagent that cannot be read, or that has run no
        Turn yet, is left out.
        """
        listed = await self._list()
        reads = await asyncio.gather(
            *(self._read(item.session.id, turns=_LATEST_TURN) for item in listed),
            return_exceptions=True,
        )
        statuses: dict[str, SubagentRunStatus] = {}
        for item, read in zip(listed, reads, strict=True):
            if isinstance(read, BaseException):
                if not isinstance(read, Exception):
                    raise read
                logger.warning(
                    "Could not read subagent Session %s", item.session.id, exc_info=read
                )
                continue
            status = _status(read)
            if status is not None:
                statuses[item.session.id] = status
        return statuses

    # 导读 · 读取状态时区分已读成功、未读到和执行失败。
    # 导读 · 暂时读不到不能伪装成任务成功。
    async def readings(self, deadline: float) -> list[SubagentReading]:
        """Each listed subagent in spawn order, with its status, usage and spawn.

        The listing must finish by ``deadline``, an event-loop time, or this
        raises ``TimeoutError``. Each subagent's read, and the root's read for
        the spawns, are given up at ``deadline``: the subagent is still listed.
        A subagent's spawn is the root's latest successful ``agents.spawn`` call
        with its name started before it: a spawn result names no Session.
        """
        async with asyncio.timeout_at(deadline):
            listed = await self._list()
        listed.sort(key=lambda item: (item.session.created_at, item.session.id))
        spawns = asyncio.ensure_future(
            _by(deadline, self._spawns(), f"the spawns of Session {self._root_id}")
        )
        reads = await asyncio.gather(
            *(
                _by(
                    deadline,
                    self._read(item.session.id, turns=_LATEST_TURN),
                    f"subagent Session {item.session.id}",
                )
                for item in listed
            )
        )
        calls = await spawns
        readings: list[SubagentReading] = []
        for item, read in zip(listed, reads, strict=True):
            spawn = next(
                (
                    call
                    for call in reversed(calls or [])
                    if _spawned_name(call) == item.name
                    and call.created_at <= item.session.created_at
                ),
                None,
            )
            readings.append(
                SubagentReading(
                    session_id=item.session.id,
                    name=item.name,
                    agent_type=item.config_name,
                    status=_reading_status(
                        item, read, spawned=None if calls is None else spawn is not None
                    ),
                    usage=_usage(read),
                    spawn_entry_id=spawn.id if spawn is not None else None,
                    spawn_call_id=spawn.tool_call_id if spawn is not None else None,
                )
            )
        return readings

    async def _spawns(self) -> list[ToolCallHistoryEntry]:
        """The root's ``agents.spawn`` calls that did not fail, in history order."""
        read = await self._transport.request(
            "app_server/session/read",
            SessionReadParams(session_id=self._root_id, history=_ALL_HISTORY),
            SessionReadResponse,
        )
        entries = read.state.history.items if read.state.history is not None else []
        failed = {
            entry.tool_call_id
            for entry in entries
            if isinstance(entry, ToolResultHistoryEntry) and entry.error is not None
        }
        return [
            entry
            for entry in entries
            if isinstance(entry, ToolCallHistoryEntry)
            and entry.name == SPAWN_TOOL
            and entry.tool_call_id not in failed
        ]

    # 导读 · 对照运行中的回合标识，确认中断目标与复核任务相符。
    async def _interrupt(
        self, subagent: _RunningSubagent | _UnreadSubagent, reason: str
    ) -> SubagentInterruptResult:
        """Interrupt ``subagent``'s Turn, or the Turn it started since it was read.

        A subagent whose Turn ended before the interrupt is read again: one that
        started another Turn meanwhile gets that one interrupted, once; one that
        is idle is reported not running.
        """
        if isinstance(subagent, _UnreadSubagent):
            return _result(
                subagent, SubagentInterruptOutcome.FAILED, error=subagent.error
            )
        try:
            if await self._interrupt_turn(
                subagent.session_id, subagent.turn_id, reason
            ):
                return _result(subagent, SubagentInterruptOutcome.INTERRUPTED)
            turn_id = (await self._read(subagent.session_id)).state.active_turn_id
            if turn_id is not None and await self._interrupt_turn(
                subagent.session_id, turn_id, reason
            ):
                return _result(subagent, SubagentInterruptOutcome.INTERRUPTED)
        except Exception as exc:
            logger.warning(
                "Could not interrupt subagent %s", subagent.name, exc_info=True
            )
            return _result(
                subagent,
                SubagentInterruptOutcome.FAILED,
                error=f"{type(exc).__name__}: {exc}",
            )
        return _result(subagent, SubagentInterruptOutcome.NOT_RUNNING)

    async def _interrupt_turn(self, session_id: str, turn_id: str, reason: str) -> bool:
        """Interrupt ``turn_id``; False when it is no longer the active Turn."""
        try:
            async with self._refusals(_no_active_turn):
                await self._transport.request(
                    "app_server/session/turn/interrupt",
                    TurnInterruptParams(
                        session_id=session_id, expected_turn_id=turn_id, reason=reason
                    ),
                    TurnInterruptResponse,
                )
        except HarnessStaleTurnError:
            return False
        return True

    async def _running(self) -> list[_RunningSubagent | _UnreadSubagent]:
        """The subagents with a Turn running, or that could not be read, in name
        order.
        """
        listed = [
            item for item in await self._list() if item.session.status != "terminated"
        ]
        reads = await asyncio.gather(
            *(self._read(item.session.id) for item in listed), return_exceptions=True
        )
        found: list[_RunningSubagent | _UnreadSubagent] = []
        for item, read in zip(listed, reads, strict=True):
            if isinstance(read, BaseException):
                if not isinstance(read, Exception):
                    raise read
                if isinstance(read, UnsupportedSessionProcedureError):
                    # The local transport refuses a subagent it has not loaded,
                    # or that left the tree: it runs no Turn. Another runtime's
                    # refusal is not recognised here and counts as unread, so
                    # a wait never settles early on it.
                    self._logged_read_errors.pop(item.session.id, None)
                    continue
                error = self._record_read_error(item.session.id, read)
                found.append(
                    _UnreadSubagent(
                        session_id=item.session.id,
                        name=item.name,
                        agent_type=item.config_name,
                        error=error,
                    )
                )
                continue
            self._logged_read_errors.pop(item.session.id, None)
            turn_id = read.state.active_turn_id
            if turn_id is not None:
                found.append(
                    _RunningSubagent(
                        session_id=item.session.id,
                        name=item.name,
                        agent_type=item.config_name,
                        turn_id=turn_id,
                        read_event_id=read.last_event_id,
                    )
                )
        active_ids = {item.session.id for item in listed}
        for session_id in list(self._logged_read_errors):
            if session_id not in active_ids:
                self._logged_read_errors.pop(session_id, None)
        return sorted(found, key=lambda subagent: subagent.name)

    def _record_read_error(self, session_id: str, exc: Exception) -> str:
        """Format a subagent read error and warn once per distinct error."""
        error = f"{type(exc).__name__}: {exc}"
        if self._logged_read_errors.get(session_id) != error:
            self._logged_read_errors[session_id] = error
            logger.warning(
                "Could not read subagent Session %s", session_id, exc_info=exc
            )
        return error

    def _record_list_error(self, exc: Exception) -> None:
        """Warn once per distinct ``subagents/list`` failure during ``wait``."""
        error = f"{type(exc).__name__}: {exc}"
        if self._logged_list_error != error:
            self._logged_list_error = error
            logger.warning(
                "Could not list subagents of Session %s", self._root_id, exc_info=exc
            )

    async def _list(self) -> list[SubagentSession]:
        items: list[SubagentSession] = []
        cursor: str | None = None
        while True:
            page = await self._transport.request(
                "app_server/subagents/list",
                SubagentsListParams(
                    parent_session_id=self._root_id, page=ListPageRequest(cursor=cursor)
                ),
                SubagentsListResponse,
            )
            items.extend(page.items)
            cursor = page.next_cursor
            if cursor is None:
                return items

    async def _read(
        self, session_id: str, *, turns: PageRequest | None = None
    ) -> SessionReadResponse:
        return await self._transport.request(
            "app_server/session/read",
            SessionReadParams(session_id=session_id, turns=turns),
            SessionReadResponse,
        )

    # 导读 · 沿结束条件检查何时停止监听，避免错把中间输出写进审查结论。
    async def _until_ended(
        self,
        found: Sequence[_RunningSubagent | _UnreadSubagent],
        unread_delays: dict[str, float],
    ) -> None:
        """Return once each running Turn of ``found`` ended and each unread
        subagent became readable and settled, or after ``RELIST_SECONDS``.

        Running subagents keep their ``events/read`` streams open for the whole
        ``RELIST_SECONDS`` window. Unread subagents are retried on their own
        with exponential backoff starting at ``STREAM_RETRY_SECONDS`` up to
        ``RELIST_SECONDS``, so one persistent read failure never tears down
        running streams or turns ``wait`` into a busy relist loop.
        """
        running = [sub for sub in found if isinstance(sub, _RunningSubagent)]
        unread = [sub for sub in found if isinstance(sub, _UnreadSubagent)]
        unread_ids = {sub.session_id for sub in unread}
        for session_id in list(unread_delays):
            if session_id not in unread_ids:
                unread_delays.pop(session_id, None)
        try:
            async with asyncio.timeout(RELIST_SECONDS):
                ended = await asyncio.gather(
                    *(self._turn_ended(s) for s in running),
                    *(self._unread_ended(s, unread_delays) for s in unread),
                )
        except TimeoutError:
            return
        if not all(ended):
            await asyncio.sleep(STREAM_RETRY_SECONDS)
````

</details>

<a id="node-4"></a>

## 4. 用权限矩阵检查复核员

除最终决定外，再核对两项用户能感知的细节。拒绝理由是否来自真正拒绝的一侧，合并后的询问是否覆盖两边要求。漏掉任一项都会让用户难以判断发生了什么。

测试 · [`tests/app_server/test_subagent_permissions.py`](../../../tests/app_server/test_subagent_permissions.py#L33-L430) · 第 33–430 行

<details>
<summary>展开带中文注释的源码</summary>

````python
# 导读 · 先找测试如何构造两侧规则。
# 导读 · 只有一边有规则的例子不足以验证合并。
def _permissions(
    tmp_path: Path, **tools: dict[str, Any]
) -> tuple[SubagentPermissions, UnifiedPermissionResolver]:
    """The session's resolver and the subagent half, as the session context builds them."""
    orchestrator = FakeConfigOrchestrator(build_test_agere_config(tools=tools))
    store = PermissionStore()

    def tools_for(config: Callable[[], AgereConfigSchema]) -> ToolManager:
        return ToolManager(
            config,
            defer_mcp=True,
            cwd=tmp_path,
            harness_files=HarnessFilesManager().for_session(tmp_path),
            permission_getter=store.get_tool_permission,
        )

    session = UnifiedPermissionResolver(
        tools_for(lambda: orchestrator.config), store, orchestrator
    )
    return SubagentPermissions(session, orchestrator, tools_for), session


type Decision = Literal["allow", "ask", "deny"]


def _profile(**tools: dict[str, Any]) -> Mapping[str, Any]:
    return {"tools": tools}


def _scope(pattern: str) -> dict[str, Any]:
    return {"scope": "command_pattern", "invocation_pattern": pattern}


@pytest.mark.parametrize(
    ("session", "profile", "expected"),
    [
        ("allow", "allow", "allow"),
        ("allow", "ask", "ask"),
        ("ask", "allow", "ask"),
        ("allow", "deny", "deny"),
        ("deny", "allow", "deny"),
        ("ask", "deny", "deny"),
    ],
)
# 导读 · 参数化用例把多组组合压在同一个测试里。
# 导读 · 按行手算后再看预期值。
def test_the_stricter_answer_wins(
    session: Decision, profile: Decision, expected: Decision
) -> None:
    outcome = narrower(
        PermissionOutcome(decision=session), PermissionOutcome(decision=profile)
    )

    assert outcome.decision == expected


# 导读 · 拒绝时还要保留给出拒绝的那一侧的理由，方便定位该修改哪份规则。
def test_a_refusal_keeps_the_reason_of_the_side_that_refused() -> None:
    outcome = narrower(
        PermissionOutcome(decision="allow"),
        PermissionOutcome(decision="deny", reason="matches the profile's denylist"),
    )

    assert outcome.reason == "matches the profile's denylist"


# 导读 · 两个范围合并成一次询问。
# 导读 · 既要检查询问次数，也要检查范围是否完整。
def test_two_prompts_ask_for_both_scopes_once() -> None:
    outcome = narrower(
        PermissionOutcome(
            decision="ask", required_permissions=(_scope("npm test"), _scope("ls"))
        ),
        PermissionOutcome(
            decision="ask", required_permissions=(_scope("ls"), _scope("rm x"))
        ),
    )

    assert outcome.required_permissions == (
        _scope("npm test"),
        _scope("ls"),
        _scope("rm x"),
    )


def test_a_prompt_for_the_whole_tool_covers_a_scoped_one() -> None:
    outcome = narrower(
        PermissionOutcome(decision="ask", required_permissions=(_scope("ls"),)),
        PermissionOutcome(decision="ask"),
    )

    assert outcome.required_permissions == ()


@pytest.mark.asyncio
async def test_a_profile_denylist_refuses_a_read_the_session_allows(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session that reads anything, and a profile that also reads
    anything but denies one directory.
    *Do*: Resolve a read inside that directory and one outside it.
    *Assert*: The first is refused and the second runs.
    """
    # Prepare
    permissions, _ = _permissions(tmp_path, read_file={"permission": "always"})
    resolve = permissions.resolver_for(
        _profile(
            read_file={"permission": "always", "denylist": [f"{tmp_path}/secret/*"]}
        )
    )

    # Do
    secret = await resolve(
        "file_system.read_file", {"path": str(tmp_path / "secret" / "token.txt")}
    )
    notes = await resolve("file_system.read_file", {"path": str(tmp_path / "notes")})

    # Assert
    assert secret.decision == "deny"
    assert notes.decision == "allow"


@pytest.mark.asyncio
async def test_a_profile_ask_prompts_for_a_tool_the_session_runs_unattended(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session that writes files unattended, and a profile that asks.
    *Do*: Resolve a write.
    *Assert*: It asks, so the profile's ``ask`` holds against the session's grant.
    """
    # Prepare
    permissions, _ = _permissions(tmp_path, write_file={"permission": "always"})
    resolve = permissions.resolver_for(_profile(write_file={"permission": "ask"}))

    # Do
    outcome = await resolve(
        "file_system.write_file", {"path": str(tmp_path / "a.txt"), "content": "x"}
    )

    # Assert
    assert outcome.decision == "ask"


@pytest.mark.asyncio
async def test_a_profile_allowlist_runs_its_commands_and_asks_for_the_rest(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session that runs any command, and a profile that asks for
    commands except an allowlisted one.
    *Do*: Resolve the allowlisted command and another one.
    *Assert*: The first runs and the second asks.
    """
    # Prepare
    permissions, _ = _permissions(tmp_path, bash={"permission": "always"})
    resolve = permissions.resolver_for(
        _profile(bash={"permission": "ask", "allowlist": ["npm test"]})
    )

    # Do
    allowlisted = await resolve("file_system.bash", {"command": "npm test"})
    other = await resolve("file_system.bash", {"command": "make deploy"})

    # Assert
    assert allowlisted.decision == "allow"
    assert other.decision == "ask"


@pytest.mark.asyncio
async def test_a_profile_cannot_run_a_command_the_session_asks_for(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session that asks for a command, and a profile that allowlists it.
    *Do*: Resolve that command.
    *Assert*: It still asks. A profile narrows the session; it never grants past
    it, whoever wrote it.
    """
    # Prepare
    permissions, _ = _permissions(tmp_path)
    resolve = permissions.resolver_for(
        _profile(bash={"permission": "always", "allowlist": ["make deploy"]})
    )

    # Do
    outcome = await resolve("file_system.bash", {"command": "make deploy"})

    # Assert
    assert outcome.decision == "ask"


@pytest.mark.asyncio
async def test_a_grant_given_to_the_session_answers_the_subagent_too(
    tmp_path: Path,
) -> None:
    """*Prepare*: A subagent prompt for a command both sides ask about.
    *Do*: Grant it for the session through the session's resolver, as an approval
    does, and resolve it again.
    *Assert*: It runs: the subagent shares the session's memory of approvals.
    """
    # Prepare
    permissions, session = _permissions(tmp_path)
    resolve = permissions.resolver_for(_profile(bash={"permission": "ask"}))
    asked = await resolve("file_system.bash", {"command": "make deploy"})
    assert asked.decision == "ask"

    # Do
    await session.grant(
        "file_system.bash",
        tuple(
            RequiredPermission.model_validate(rp, by_alias=True, by_name=False)
            for rp in asked.required_permissions
        ),
        permanent=False,
    )
    again = await resolve("file_system.bash", {"command": "make deploy"})

    # Assert
    assert again.decision == "allow"


@pytest.mark.asyncio
async def test_a_reloaded_allowlist_reaches_a_subagent_that_already_made_a_call(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A session that asks for commands, and a subagent whose profile
    leaves the command rules to the session and has already asked once.
    *Do*: Allowlist the command in the user config and reload it, as ``/reload``
    does, then resolve the same command again.
    *Assert*: The subagent's next call follows the reloaded allowlist.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["tools"] = {"bash": {"permission": "ask"}}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    orchestrator = await build_default_orchestrator()
    store = PermissionStore()

    def tools_for(config: Callable[[], AgereConfigSchema]) -> ToolManager:
        return ToolManager(
            config,
            defer_mcp=True,
            cwd=tmp_path,
            harness_files=HarnessFilesManager().for_session(tmp_path),
            permission_getter=store.get_tool_permission,
        )

    session = UnifiedPermissionResolver(
        tools_for(lambda: orchestrator.config), store, orchestrator
    )
    resolve = SubagentPermissions(session, orchestrator, tools_for).resolver_for(
        _profile(bash={"denylist": ["rm -rf /"]})
    )
    before = await resolve("file_system.bash", {"command": "curl example.com"})
    assert before.decision == "ask"

    # Do
    config["tools"] = {"bash": {"permission": "ask", "allowlist": ["curl"]}}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    await orchestrator.reload()
    after = await resolve("file_system.bash", {"command": "curl example.com"})

    # Assert
    assert after.decision == "allow"


@pytest.mark.asyncio
async def test_an_always_rule_written_to_the_config_file_reaches_a_subagent_at_once(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A session that asks for commands, wired to read the config
    files at each call, and a subagent whose profile leaves the command rules
    to the session and has already asked once.
    *Do*: Add the command to the user config's ``allowlist_extra``, as another
    session, Settings or a hand edit does, with no reload; then remove it.
    *Assert*: The subagent's next call is allowed, then asks again.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))

    def write_bash(settings: dict[str, Any]) -> None:
        config["tools"] = {"bash": {"permission": "ask", **settings}}
        config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    write_bash({})
    orchestrator = await build_default_orchestrator()
    store = PermissionStore()

    def tools_for(config: Callable[[], AgereConfigSchema]) -> ToolManager:
        return ToolManager(
            config,
            defer_mcp=True,
            cwd=tmp_path,
            harness_files=HarnessFilesManager().for_session(tmp_path),
            permission_getter=store.get_tool_permission,
        )

    live = PermissionConfig(orchestrator)
    session = UnifiedPermissionResolver(
        tools_for(lambda: live.config), store, orchestrator, permission_config=live
    )
    resolve = SubagentPermissions(session, orchestrator, tools_for).resolver_for(
        _profile(bash={"denylist": ["rm -rf /"]})
    )
    npm_test: JsonObject = {"command": "npm test"}
    before = await resolve("file_system.bash", npm_test)

    # Do
    write_bash({"allowlist_extra": ["npm test"]})
    added = await resolve("file_system.bash", npm_test)
    write_bash({})
    removed = await resolve("file_system.bash", npm_test)

    # Assert
    assert (await session.resolve("file_system.bash", npm_test)).decision == "ask"
    assert [before.decision, added.decision, removed.decision] == [
        "ask",
        "allow",
        "ask",
    ]


@pytest.mark.asyncio
async def test_a_profile_follows_its_session_into_another_directory(
    tmp_path: Path,
) -> None:
    """*Prepare*: A profile resolver that has already judged a call in the
        session's checkout, and a session that then moves to a worktree.
    *Do*: Write a file in the worktree through the profile.
    *Assert*: The write is inside the workdir again, as for the session.
    """
    # Prepare
    checkout = tmp_path / "checkout"
    worktree = tmp_path / "worktree"
    checkout.mkdir()
    worktree.mkdir()
    cwd = [checkout]
    orchestrator = FakeConfigOrchestrator(
        build_test_agere_config(tools={"write_file": {"permission": "always"}})
    )
    store = PermissionStore()

    def tools_for(config: Callable[[], AgereConfigSchema]) -> ToolManager:
        tools = ToolManager(
            config,
            defer_mcp=True,
            cwd=checkout,
            harness_files=HarnessFilesManager().for_session(checkout),
            permission_getter=store.get_tool_permission,
        )
        if cwd[0] != checkout:
            tools.move_to(cwd[0], [cwd[0]])
        return tools

    session = UnifiedPermissionResolver(
        tools_for(lambda: orchestrator.config), store, orchestrator
    )
    resolve = SubagentPermissions(
        session, orchestrator, tools_for, cwd=lambda: cwd[0]
    ).resolver_for(_profile(write_file={"permission": "always"}))
    write: JsonObject = {"path": str(worktree / "notes.md"), "content": "x"}
    before = await resolve("file_system.write_file", write)

    # Do
    cwd[0] = worktree
    session.move_to(worktree, [worktree])
    after = await resolve("file_system.write_file", write)

    # Assert
    assert before.decision == "ask"
    assert after.decision == "allow"


@pytest.mark.asyncio
async def test_a_profile_that_asks_for_auto_approve_still_asks_under_an_ask_session(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session on `ask` and a subagent profile that sets
    `bypass_tool_permissions`, `safety = "yolo"` and `permission = "always"`.
    *Do*: Resolve a write and a command through the profile.
    *Assert*: Both still ask: a profile never grants past its session.
    """
    # Prepare
    permissions, _ = _permissions(tmp_path)
    resolve = permissions.resolver_for({
        "bypass_tool_permissions": True,
        "safety": "yolo",
        "auto_approve": True,
        "tools": {
            "write_file": {"permission": "always"},
            "bash": {"permission": "always", "allowlist": ["*"]},
        },
    })

    # Do
    write = await resolve(
        "file_system.write_file", {"path": str(tmp_path / "x.txt"), "content": "x"}
    )
    command = await resolve("file_system.bash", {"command": "rm -rf build"})

    # Assert
    assert write.decision == "ask"
    assert command.decision == "ask"
````

</details>

## 回到案例

令父侧允许、代理侧拒绝，再交换两侧。两次都应拒绝。若两边都要求询问，就要检查提问覆盖的范围。口头说只读无法替代实际权限配置。

[回到第 12 章](../12-extensions.md)
