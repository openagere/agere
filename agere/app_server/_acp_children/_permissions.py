"""Read-only ACP inspection policy and session grant eligibility."""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
from pathlib import Path
import re
import shlex
from typing import Literal
from urllib.parse import urlsplit

from agere.app_server._acp_children._acp_client import PermissionRequest
from agere.core.tools.builtins._shell_command_policy import (
    analyze_shell_command_policy,
    git_repository_requires_approval,
    reads_only,
)
from agere.core.tools.builtins.web_fetch import ValidatedUrl, parse_and_validate_url
from agere.core.tools.utils import DEFAULT_SENSITIVE_PATTERNS, matches_sensitive_pattern
from agere.utils.platform import is_windows

SESSION_ALLOW_ALL_KEY = "session:allow_all"
_MAX_SESSION_COMMANDS = 128
_COMMAND_FIELDS = frozenset({"command", "cmd", "CommandLine", "command_line"})
_CWD_FIELDS = frozenset({
    "cwd",
    "workdir",
    "working_directory",
    "workingDirectory",
    "Cwd",
})
_BENIGN_EXECUTE_META_FIELDS = frozenset({
    "description",
    "toolSummary",
    "tool_summary",
    "WaitMsBeforeAsync",
    "wait_ms_before_async",
    "timeout",
    "timeout_seconds",
    "SafeToAutoRun",
    "safe_to_auto_run",
})
_COMPOUND_OPERATOR_SPLIT_RE = re.compile(r"[|;&(){}<\r\n]+")
_EMBEDDED_SENSITIVE_SPLIT_RE = re.compile(r"[\s='\",;:()\[\]{}]+")
_MUTATING_SHELL_COMMANDS = frozenset({
    "ac",
    "add-content",
    "chgrp",
    "chmod",
    "chown",
    "clc",
    "clear-content",
    "copy",
    "copy-item",
    "cp",
    "cpi",
    "dd",
    "del",
    "erase",
    "install",
    "ln",
    "md",
    "mi",
    "mkdir",
    "mktemp",
    "move",
    "move-item",
    "mv",
    "new-item",
    "ni",
    "out-file",
    "patch",
    "remove-item",
    "rename-item",
    "ri",
    "rm",
    "rmdir",
    "rni",
    "robocopy",
    "sc",
    "set-content",
    "tee",
    "touch",
    "truncate",
    "xcopy",
})
_MUTATING_TOOL_KINDS = frozenset({"edit", "delete", "move", "switch_mode"})
_MIN_GIT_TOKENS = 2

# Block shell chaining, redirection, command substitution, PowerShell ScriptBlocks/subexpressions, and control chars.
_SHELL_META_RE = re.compile(r"[;&><`{}()@^\r\n\x0b\x0c*?\[\]$%]|\|\|")
_POWERSHELL_INVOKE_RE = re.compile(r"\b(invoke-expression|iex)\b", re.IGNORECASE)
_SAFE_DIR_SLASH_FLAGS = frozenset({"/a", "/b", "/l", "/n", "/q", "/w"})
_SAFE_DIR_SLASH_PREFIXES = ("/a:", "/o:", "/t:")
_SAFE_FINDSTR_SLASH_FLAGS = frozenset({
    "/b",
    "/e",
    "/i",
    "/l",
    "/m",
    "/n",
    "/o",
    "/p",
    "/r",
    "/v",
    "/x",
})
_READ_INPUT_PATH_KEYS = (
    "path",
    "file_path",
    "filePath",
    "directory",
    "dir",
    "cwd",
    "target_file",
    "targetFile",
    "TargetFile",
    "AbsolutePath",
    "SearchPath",
    "DirectoryPath",
    "uri",
)
_READ_INPUT_LIST_KEYS = ("paths", "files")
_SEARCH_QUERY_KEYS = frozenset({"pattern", "query", "regex"})
_MAX_RAW_INPUT_DEPTH = 6
_MAX_RAW_INPUT_ITEMS = 128

_SAFE_POSIX_COMMANDS = frozenset({
    "basename",
    "cat",
    "comm",
    "cut",
    "date",
    "diff",
    "dirname",
    "du",
    "file",
    "find",
    "fmt",
    "fold",
    "grep",
    "head",
    "ls",
    "nl",
    "pwd",
    "readlink",
    "rg",
    "stat",
    "tail",
    "tr",
    "tree",
    "uniq",
    "wc",
    "which",
})
_SAFE_WINDOWS_COMMANDS = frozenset({
    "dir",
    "findstr",
    "get-childitem",
    "get-content",
    "get-location",
    "select-string",
    "type",
    "where",
})
_SAFE_PIPE_FILTERS = frozenset({
    "cut",
    "findstr",
    "fl",
    "format-list",
    "format-table",
    "ft",
    "grep",
    "head",
    "measure",
    "measure-object",
    "out-string",
    "select",
    "select-object",
    "sort",
    "sort-object",
    "tail",
    "uniq",
    "wc",
})

_SAFE_GIT_SUBCOMMANDS = frozenset({
    "blame",
    "branch",
    "diff",
    "grep",
    "log",
    "ls-files",
    "merge-base",
    "rev-parse",
    "shortlog",
    "show",
    "status",
    "tag",
})
_UNSAFE_GIT_GLOBAL_FLAGS = frozenset({
    "-c",
    "-C",
    "-o",
    "--config-env",
    "--exec-path",
    "--ext-diff",
    "--git-dir",
    "--open-files-in-pager",
    "--output",
    "--work-tree",
})
_UNSAFE_GIT_GLOBAL_PREFIXES = (
    "--config-env=",
    "--exec-path=",
    "--git-dir=",
    "--open-files-in-pager=",
    "--output=",
    "--work-tree=",
)
_SAFE_GIT_LIST_SHORT_CHARS = frozenset("arvl")
_SAFE_GIT_LIST_LONG_FLAGS = frozenset({
    "--all",
    "--color",
    "--contains",
    "--format",
    "--list",
    "--merged",
    "--no-color",
    "--no-merged",
    "--points-at",
    "--remotes",
    "--show-current",
    "--sort",
    "--verbose",
})
_SAFE_GIT_LIST_LONG_PREFIXES = (
    "--color=",
    "--contains=",
    "--format=",
    "--merged=",
    "--no-merged=",
    "--points-at=",
    "--sort=",
)
_EXTRA_SENSITIVE_PATTERNS: tuple[str, ...] = (
    "**/.ssh/*",
    "**/.aws/*",
    "**/.npmrc",
    "**/.netrc",
    "**/*.pem",
    "**/*.key",
    "**/id_rsa",
    "**/id_rsa.*",
    "**/id_ed25519",
    "**/id_ed25519.*",
)
_DEFAULT_ACP_SENSITIVE_PATTERNS: list[str] = [
    *DEFAULT_SENSITIVE_PATTERNS,
    *_EXTRA_SENSITIVE_PATTERNS,
]


_MIN_QUOTED_LEN = 2
_DRIVE_PREFIX_LEN = 2
_PS_PROVIDER_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]+:")
_GIT_STAGE_PATH_RE = re.compile(r"^:[0-3]:")


def _is_uri_or_provider(value: str) -> bool:
    return (
        "://" in value
        or value.lower().startswith("file:")
        or bool(_PS_PROVIDER_RE.match(value))
    )


def _git_colon_path(token: str) -> str | None:
    if ":" not in token:
        return None
    if _GIT_STAGE_PATH_RE.match(token):
        return token[3:]
    if token.startswith(":"):
        return token[1:]
    return token.partition(":")[2]


def _strip_quotes(token: str) -> str:
    if (
        len(token) >= _MIN_QUOTED_LEN
        and token[0] == token[-1]
        and token[0] in {"'", '"'}
    ):
        return token[1:-1]
    return token


def _workspace_directory(directory: object, workspace: Path) -> bool:
    if not isinstance(directory, str) or not directory.strip():
        return False
    try:
        # Path and Git checks apply to this root, not a different command cwd.
        return (workspace / directory).resolve(strict=True) == workspace.resolve(
            strict=True
        )
    except (OSError, RuntimeError, ValueError):
        return False


def explicit_command(raw: object) -> str | None:
    """Return only a single command supplied without ambiguous extra inputs."""
    if isinstance(raw, str):
        return raw if raw.strip() else None
    if not isinstance(raw, dict) or raw.keys() - _COMMAND_FIELDS - _CWD_FIELDS:
        return None
    commands = _COMMAND_FIELDS.intersection(raw)
    directories = _CWD_FIELDS.intersection(raw)
    if len(commands) != 1 or len(directories) > 1:
        return None
    command = raw[next(iter(commands))]
    if not isinstance(command, str) or not command.strip():
        return None
    return command


def _extract_execute_command_for_display(raw: object) -> str | None:
    """Return a command string when only command, cwd, and benign display/timeout keys exist."""
    if isinstance(raw, str):
        return raw if raw.strip() else None
    if not isinstance(raw, dict):
        return None
    if raw.keys() - _COMMAND_FIELDS - _CWD_FIELDS - _BENIGN_EXECUTE_META_FIELDS:
        return None
    commands = _COMMAND_FIELDS.intersection(raw)
    directories = _CWD_FIELDS.intersection(raw)
    if len(commands) != 1 or len(directories) > 1:
        return None
    command = raw[next(iter(commands))]
    if not isinstance(command, str) or not command.strip():
        return None
    return command


def display_command(raw: object) -> str | None:
    """Return an explicit command for user display, allowing benign metadata keys."""
    return explicit_command(raw) or _extract_execute_command_for_display(raw)


def _extract_execute_command_for_session_all(
    raw: object, workspace: Path, patterns: list[str]
) -> str | None:
    command = _extract_execute_command_for_display(raw)
    if command is None:
        return None
    if isinstance(raw, dict):
        for key in _CWD_FIELDS.intersection(raw):
            cwd_val = raw[key]
            if not isinstance(cwd_val, str) or not _is_safe_path(
                cwd_val, workspace, patterns
            ):
                return None
        for key in _BENIGN_EXECUTE_META_FIELDS.intersection(raw):
            val = raw[key]
            if val is not None and not isinstance(val, (str, int, float, bool)):
                return None
            if isinstance(val, str) and not _string_value_safe(
                val, workspace, patterns
            ):
                return None
    return command


def _has_output_redirection(command: str) -> bool:
    """Return True when an unquoted ``>`` appears anywhere in ``command``."""
    quote: str | None = None
    escaped = False
    for ch in command:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and quote != "'":
            escaped = True
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in {"'", '"'}:
            quote = ch
        elif ch == ">":
            return True
    return False


def _token_fragments_safe(token: str, workspace: Path, patterns: list[str]) -> bool:
    if not _string_value_safe(token, workspace, patterns):
        return False
    return all(
        _string_value_safe(fragment, workspace, patterns)
        for fragment in _EMBEDDED_SENSITIVE_SPLIT_RE.split(token)
        if fragment
    )


def _segment_safe_for_session_all(
    segment: str, workspace: Path, patterns: list[str]
) -> bool:
    try:
        raw_tokens = shlex.split(segment, posix=not is_windows())
    except ValueError:
        raw_tokens = segment.split()
    if not raw_tokens:
        return True
    tokens = [_strip_quotes(tok) for tok in raw_tokens]
    cmd = tokens[0].lower().removesuffix(".exe")
    args = tokens[1:]
    if cmd in _MUTATING_SHELL_COMMANDS:
        return False
    if cmd == "git" and (
        not _is_safe_git_command(tokens)
        or git_repository_requires_approval(tokens, cwd=workspace)
    ):
        return False
    policy = analyze_shell_command_policy([cmd, *args])
    if policy.requires_approval or not _option_paths_safe(
        policy.option_path_values, workspace, patterns
    ):
        return False
    return all(
        _operand_is_safe(tok, workspace, patterns, cmd=cmd)
        and _token_fragments_safe(tok, workspace, patterns)
        for tok in tokens
    )


def _command_tokens_within_workspace_and_nonsensitive(
    command: str, workspace: Path, patterns: list[str]
) -> bool:
    if any(ch in command for ch in "\r\n\x00\x0b\x0c") or _has_output_redirection(
        command
    ):
        return False
    segments = [
        part.strip()
        for part in _COMPOUND_OPERATOR_SPLIT_RE.split(command)
        if part.strip()
    ]
    return bool(segments) and all(
        _segment_safe_for_session_all(segment, workspace, patterns)
        for segment in segments
    )


def _verified_command(raw: object, workspace: Path) -> str | None:
    command = explicit_command(raw)
    if command and isinstance(raw, dict):
        for key in _CWD_FIELDS.intersection(raw):
            if not _workspace_directory(raw[key], workspace):
                return None
    return command


def command_directory(request: PermissionRequest) -> str | None:
    raw = request.raw_input
    if not isinstance(raw, dict):
        return None
    return (
        ", ".join(str(raw[key]) for key in sorted(_CWD_FIELDS.intersection(raw)))
        or None
    )


def _has_windows_drive(raw_path: str) -> bool:
    return (
        len(raw_path) >= _DRIVE_PREFIX_LEN
        and raw_path[1] == ":"
        and raw_path[0].isalpha()
    )


def _is_safe_path(
    raw_path: str, workspace: Path, sensitive_patterns: list[str]
) -> bool:
    if not raw_path or "\x00" in raw_path:
        return False
    if raw_path.startswith("~") or _is_uri_or_provider(raw_path):
        return False
    if not is_windows() and (_has_windows_drive(raw_path) or raw_path.startswith("\\")):
        return False
    try:
        root = workspace.resolve()
        candidate = Path(raw_path)
        resolved = (
            candidate.resolve()
            if candidate.is_absolute()
            else (root / candidate).resolve()
        )
    except (OSError, RuntimeError, ValueError):
        return False
    if not resolved.is_relative_to(root):
        return False
    return not matches_sensitive_pattern(str(resolved), sensitive_patterns)


def _looks_like_path(token: str) -> bool:
    if not token or token == "-":
        return False
    if token.startswith(("/", "\\", "./", ".\\", "../", "..\\", "~")):
        return True
    if "://" in token or token.lower().startswith("file:"):
        return True
    if _has_windows_drive(token):
        return True
    if "/" in token or "\\" in token or token.startswith("."):
        return True
    return False


def _locations_safe(
    locations: tuple[str, ...], workspace: Path, sensitive_patterns: list[str]
) -> bool:
    return all(
        not any(char in loc for char in "*?[]")
        and _is_safe_path(loc, workspace, sensitive_patterns)
        for loc in locations
    )


def _is_safe_git_branch_or_tag(args: list[str]) -> bool:
    for tok in args:
        if tok == "--":
            return False
        if tok.startswith("--"):
            if tok in _SAFE_GIT_LIST_LONG_FLAGS or tok.startswith(
                _SAFE_GIT_LIST_LONG_PREFIXES
            ):
                continue
            return False
        if tok.startswith("-") and len(tok) > 1:
            if all(ch in _SAFE_GIT_LIST_SHORT_CHARS for ch in tok[1:]):
                continue
            return False
        # Any positional argument to branch/tag can create a branch or tag.
        return False
    return True


def _is_safe_git_command(tokens: list[str]) -> bool:
    if len(tokens) < _MIN_GIT_TOKENS:
        return False
    sub = tokens[1].lower()
    if sub not in _SAFE_GIT_SUBCOMMANDS:
        return False
    if any(
        tok in _UNSAFE_GIT_GLOBAL_FLAGS or tok.startswith(_UNSAFE_GIT_GLOBAL_PREFIXES)
        for tok in tokens[1:]
    ):
        return False
    args = tokens[2:]
    if (
        any(tok.startswith(":(") for tok in args)
        or (sub == "diff" and "--no-index" in args)
        or (sub == "grep" and any(tok == "-O" or tok.startswith("-O") for tok in args))
    ):
        return False
    return _is_safe_git_branch_or_tag(args) if sub in {"branch", "tag"} else True


def _has_unsafe_reader_flag(cmd: str, args: list[str]) -> bool:
    if cmd == "rg":
        return any(
            tok in {"--pre", "--pre-glob"} or tok.startswith(("--pre=", "--pre-glob="))
            for tok in args
        )
    if cmd == "sort":
        return any(
            tok in {"-o", "--output", "--files0-from", "--compress-program"}
            or tok.startswith((
                "-o",
                "--output=",
                "--files0-from=",
                "--compress-program=",
            ))
            for tok in args
        )
    if cmd == "find":
        return any(
            tok
            in {
                "-exec",
                "-execdir",
                "-ok",
                "-okdir",
                "-delete",
                "-fprint",
                "-fprint0",
                "-fprintf",
                "-fls",
            }
            for tok in args
        )
    if cmd == "tree":
        return any(tok in {"-o", "--output"} or tok.startswith("-o") for tok in args)
    return False


def _is_sensitive_operand(
    token: str, workspace: Path, sensitive_patterns: list[str]
) -> bool:
    if not token or token == "-" or "\x00" in token:
        return False
    try:
        candidate = Path(token)
        resolved = (
            candidate.resolve()
            if candidate.is_absolute()
            else (workspace.resolve() / candidate).resolve()
        )
    except (OSError, RuntimeError, ValueError):
        return True
    return matches_sensitive_pattern(str(resolved), sensitive_patterns)


def _is_safe_windows_slash_flag(cmd: str, token: str) -> bool:
    lowered = token.lower()
    if cmd == "dir":
        if lowered in _SAFE_DIR_SLASH_FLAGS:
            return True
        if lowered.startswith(_SAFE_DIR_SLASH_PREFIXES):
            suffix = lowered.split(":", 1)[1]
            return bool(suffix) and suffix.replace("-", "").isalnum()
        return False
    if cmd == "findstr":
        return lowered in _SAFE_FINDSTR_SLASH_FLAGS
    return False


def _operand_is_safe(
    tok: str, workspace: Path, sensitive_patterns: list[str], *, cmd: str
) -> bool:
    if _is_safe_windows_slash_flag(cmd, tok):
        return True
    if tok.startswith("-"):
        if "=" in tok:
            value = tok.split("=", 1)[1]
        elif ":" in tok:
            value = tok.split(":", 1)[1]
        else:
            return "/" not in tok and "\\" not in tok
    else:
        value = tok
        if cmd == "git" and (git_path := _git_colon_path(value)) is not None:
            return (
                bool(git_path)
                and _is_safe_path(git_path, workspace, sensitive_patterns)
                and not _is_sensitive_operand(git_path, workspace, sensitive_patterns)
            )
    if (
        "://" in value
        or value.lower().startswith("file:")
        or (cmd in _SAFE_WINDOWS_COMMANDS and _PS_PROVIDER_RE.match(value))
    ):
        return False
    if _looks_like_path(value):
        return _is_safe_path(value, workspace, sensitive_patterns)
    return not _is_sensitive_operand(value, workspace, sensitive_patterns)


def _operands_are_safe(
    args: list[str], workspace: Path, sensitive_patterns: list[str], *, cmd: str = ""
) -> bool:
    return all(
        _operand_is_safe(tok, workspace, sensitive_patterns, cmd=cmd) for tok in args
    )


def _option_paths_safe(
    paths: tuple[str, ...], workspace: Path, sensitive_patterns: list[str]
) -> bool:
    return all(_is_safe_path(path, workspace, sensitive_patterns) for path in paths)


def _has_unsafe_windows_search_flag(cmd: str, args: list[str]) -> bool:
    if cmd in {"get-childitem", "dir", "ls"}:
        return any(
            arg.lower().split(":", 1)[0]
            in {
                "/s",
                "-r",
                "-re",
                "-rec",
                "-recu",
                "-recur",
                "-recurs",
                "-recurse",
                "-depth",
            }
            for arg in args
        )
    if cmd == "findstr":
        return any(
            arg.lower() == "/s" or arg.lower().startswith(("/g", "/f", "/d"))
            for arg in args
        )
    return False


def _segment_command_allowed(
    cmd: str,
    args: list[str],
    *,
    allow_filters: bool,
    workspace: Path,
    sensitive_patterns: list[str],
) -> bool:
    if _has_unsafe_windows_search_flag(cmd, args):
        return False
    if cmd == "git":
        if not _is_safe_git_command([cmd, *args]) or git_repository_requires_approval(
            [cmd, *args], cwd=workspace
        ):
            return False
    elif cmd in _SAFE_POSIX_COMMANDS or (allow_filters and cmd in _SAFE_PIPE_FILTERS):
        if _has_unsafe_reader_flag(cmd, args):
            return False
    elif cmd not in _SAFE_WINDOWS_COMMANDS:
        return False
    policy = analyze_shell_command_policy([cmd, *args])
    if policy.requires_approval or policy.reads_recursively:
        return False
    return _option_paths_safe(policy.option_path_values, workspace, sensitive_patterns)


def _is_safe_readonly_segment(
    segment: str, *, allow_filters: bool, workspace: Path, sensitive_patterns: list[str]
) -> bool:
    try:
        raw_tokens = shlex.split(segment, posix=not is_windows())
    except ValueError:
        return False
    if not raw_tokens:
        return False
    tokens = [_strip_quotes(tok) for tok in raw_tokens]
    cmd = tokens[0].lower().removesuffix(".exe")
    args = tokens[1:]
    if not _segment_command_allowed(
        cmd,
        args,
        allow_filters=allow_filters,
        workspace=workspace,
        sensitive_patterns=sensitive_patterns,
    ):
        return False
    return _operands_are_safe(args, workspace, sensitive_patterns, cmd=cmd)


def _is_safe_readonly_command(
    request: PermissionRequest,
    workspace: Path,
    sensitive_patterns: list[str] | None = None,
) -> bool:
    text = _verified_command(request.raw_input, workspace)
    if not text or _SHELL_META_RE.search(text) or _POWERSHELL_INVOKE_RE.search(text):
        return False
    patterns = (
        sensitive_patterns
        if sensitive_patterns is not None
        else _DEFAULT_ACP_SENSITIVE_PATTERNS
    )
    if request.locations and not _locations_safe(
        request.locations, workspace, patterns
    ):
        return False
    segments = [part.strip() for part in text.split("|")]
    if not segments or any(not seg for seg in segments):
        return False
    return _is_safe_readonly_segment(
        segments[0],
        allow_filters=False,
        workspace=workspace,
        sensitive_patterns=patterns,
    ) and all(
        _is_safe_readonly_segment(
            seg, allow_filters=True, workspace=workspace, sensitive_patterns=patterns
        )
        for seg in segments[1:]
    )


def extract_input_paths(raw_input: object) -> tuple[str, ...]:
    if not isinstance(raw_input, dict):
        return ()
    extracted: list[str] = []
    for key in _READ_INPUT_PATH_KEYS:
        value = raw_input.get(key)
        if isinstance(value, str):
            extracted.append(value)
    for key in _READ_INPUT_LIST_KEYS:
        value = raw_input.get(key)
        if isinstance(value, list | tuple):
            extracted.extend(item for item in value if isinstance(item, str))
    return tuple(extracted)


_SENSITIVE_GLOB_MARKERS = (
    "env",
    "pem",
    "key",
    "id_rsa",
    "id_ed25519",
    ".ssh",
    ".aws",
    ".npmrc",
    ".netrc",
)


def _string_value_safe(
    value: str, workspace: Path, sensitive_patterns: list[str]
) -> bool:
    lowered = value.lower()
    if any(char in value for char in "*?[]") and (
        _looks_like_path(value)
        or any(marker in lowered for marker in _SENSITIVE_GLOB_MARKERS)
    ):
        return False
    if _looks_like_path(value):
        return _is_safe_path(value, workspace, sensitive_patterns)
    return not _is_sensitive_operand(value, workspace, sensitive_patterns)


def _raw_input_strings_safe(
    raw_input: object,
    workspace: Path,
    sensitive_patterns: list[str],
    *,
    skip_keys: frozenset[str] = frozenset(),
) -> bool:
    seen = 0

    def _walk(value: object, depth: int) -> bool:
        nonlocal seen
        if depth > _MAX_RAW_INPUT_DEPTH:
            return False
        if isinstance(value, str):
            seen += 1
            return seen <= _MAX_RAW_INPUT_ITEMS and _string_value_safe(
                value, workspace, sensitive_patterns
            )
        if isinstance(value, dict):
            return all(
                _walk(item, depth + 1)
                for key, item in value.items()
                if key not in skip_keys
            )
        if isinstance(value, list | tuple):
            return all(_walk(item, depth + 1) for item in value)
        return True

    return _walk(raw_input, 0)


@dataclass(frozen=True, slots=True)
class SessionGrant:
    key: str
    reader: str | None = None
    origin: str | None = None
    allow_session_all: bool = False

    @property
    def is_session_all_only(self) -> bool:
        return self.key == SESSION_ALLOW_ALL_KEY

    @property
    def task_key(self) -> str:
        return self.origin or self.reader or self.key

    @property
    def denial(self) -> str | None:
        if self.is_session_all_only:
            return None
        return "deny:" + (self.origin or self.key)


def _command_grant(
    request: PermissionRequest, workspace: Path, patterns: list[str]
) -> SessionGrant | None:
    raw = _verified_command(request.raw_input, workspace)
    if (
        not raw
        or _SHELL_META_RE.search(raw)
        or "|" in raw
        or _POWERSHELL_INVOKE_RE.search(raw)
    ):
        return None
    try:
        tokens = [
            _strip_quotes(token) for token in shlex.split(raw, posix=not is_windows())
        ]
    except ValueError:
        return None
    if not tokens or not re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.exe)?", tokens[0]):
        return None
    # Only readers outside the automatic list can opt in. A command
    # rejected by the stricter ACP inspection rules must stay one-shot.
    name = tokens[0].lower().removesuffix(".exe")
    policy = analyze_shell_command_policy(tokens)
    if name in _SAFE_POSIX_COMMANDS or name in _SAFE_WINDOWS_COMMANDS or name == "git":
        return None
    if (
        not reads_only(tokens)
        or policy.reads_recursively
        or not _option_paths_safe(policy.option_path_values, workspace, patterns)
        or not _operands_are_safe(tokens[1:], workspace, patterns)
    ):
        return None
    # The workspace, cwd and locations have already been checked. Bind both
    # decisions to the exact command, preserving quotes and argument spacing
    # even when the adapter changes its envelope or location metadata.
    key = hashlib.sha256(raw.encode()).hexdigest()
    return SessionGrant("execute:" + key, reader="reader:" + name)


def _validated_fetch_url(request: PermissionRequest) -> ValidatedUrl | None:
    raw = request.raw_input
    value = raw.get("url") if isinstance(raw, dict) else raw
    if not isinstance(value, str) or not value.isprintable():
        return None
    try:
        parsed = urlsplit(value)
        # Keep ambiguous authorities out of remembered adapter requests.
        if not parsed.hostname or "\\" in parsed.netloc or parsed.port == 0:
            return None
        return parse_and_validate_url(value)
    except ValueError:
        return None


def fetch_target(request: PermissionRequest) -> str:
    target = _validated_fetch_url(request)
    if target is None:
        return ""
    return target.origin + urlsplit(target.url).path


def _resolve_session_grant(
    request: PermissionRequest,
    kind: str,
    workspace: Path,
    patterns: list[str],
    *,
    locations_safe: bool,
) -> SessionGrant | None:
    if not locations_safe:
        return None
    grant: SessionGrant | None = None
    if kind == "execute":
        narrow = _command_grant(request, workspace, patterns)
        if narrow is not None:
            grant = replace(narrow, allow_session_all=True)
        else:
            cmd_text = _extract_execute_command_for_session_all(
                request.raw_input, workspace, patterns
            )
            if (
                cmd_text is not None
                and _command_tokens_within_workspace_and_nonsensitive(
                    cmd_text, workspace, patterns
                )
            ):
                grant = SessionGrant(SESSION_ALLOW_ALL_KEY, allow_session_all=True)
    elif kind == "fetch":
        target = _validated_fetch_url(request)
        if target and _raw_input_strings_safe(
            request.raw_input if isinstance(request.raw_input, dict) else None,
            workspace,
            patterns,
            skip_keys=frozenset({"url"}),
        ):
            grant = SessionGrant("fetch", origin=target.origin, allow_session_all=True)
    else:
        raw = request.raw_input
        cwd_ok = not isinstance(raw, dict) or all(
            isinstance(raw[key], str) and _is_safe_path(raw[key], workspace, patterns)
            for key in _CWD_FIELDS.intersection(raw)
        )
        if cwd_ok and _raw_input_strings_safe(raw, workspace, patterns):
            grant = SessionGrant(SESSION_ALLOW_ALL_KEY, allow_session_all=True)
    return grant


def _grant_allows(grant: SessionGrant | None, allowed_kinds: set[str]) -> bool:
    if grant is None:
        return False
    if grant.key in allowed_kinds or grant.task_key in allowed_kinds:
        return True
    return grant.allow_session_all and SESSION_ALLOW_ALL_KEY in allowed_kinds


def classify_with_grant(
    request: PermissionRequest,
    *,
    read_only: bool,
    auto_approve: bool,
    allowed_kinds: set[str],
    workspace: Path,
    sensitive_patterns: list[str] | None = None,
) -> tuple[Literal["allow", "deny", "ask"], SessionGrant | None]:
    kind = request.tool_kind or "other"
    patterns = [*_DEFAULT_ACP_SENSITIVE_PATTERNS, *(sensitive_patterns or ())]
    if read_only and kind in _MUTATING_TOOL_KINDS:
        return "deny", None
    paths = request.locations
    if kind in {"read", "search", "other"}:
        paths += extract_input_paths(request.raw_input)
    locations_safe = _locations_safe(paths, workspace, patterns)
    if kind in {"read", "search", "think"}:
        skip_keys = _SEARCH_QUERY_KEYS if kind == "search" else frozenset()
        safe = (
            locations_safe
            and (kind != "read" or bool(paths))
            and _raw_input_strings_safe(
                request.raw_input, workspace, patterns, skip_keys=skip_keys
            )
        )
        return ("allow" if safe else "ask"), None
    if kind == "execute" and _is_safe_readonly_command(request, workspace, patterns):
        return "allow", None
    grant = _resolve_session_grant(
        request, kind, workspace, patterns, locations_safe=locations_safe
    )
    if grant and grant.denial and grant.denial in allowed_kinds:
        return "deny", None
    if _grant_allows(grant, allowed_kinds) or (not read_only and auto_approve):
        return "allow", None
    if grant and len(allowed_kinds) >= _MAX_SESSION_COMMANDS:
        grant = None
    return "ask", grant


def _classify_permission(
    request: PermissionRequest,
    *,
    read_only: bool,
    auto_approve: bool,
    allowed_kinds: set[str],
    workspace: Path,
    sensitive_patterns: list[str] | None = None,
) -> Literal["allow", "deny", "ask"]:
    decision, _can_grant = classify_with_grant(
        request,
        read_only=read_only,
        auto_approve=auto_approve,
        allowed_kinds=allowed_kinds,
        workspace=workspace,
        sensitive_patterns=sensitive_patterns,
    )
    return decision
