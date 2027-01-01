from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import tomllib
from types import SimpleNamespace

import pytest

from scripts.perf import (
    __main__ as perf_main,
    client,
    home,
    launch,
    machine,
    progress,
    report,
    store_gen,
)
from scripts.perf.launch import RUNTIMES, Launcher, Variant
from scripts.perf.probe._osinfo import process_stats


def test_process_stats_include_cpu_even_without_a_native_memory_probe() -> None:
    stats = process_stats()
    assert stats["cpu_s"] is not None and stats["cpu_s"] >= 0


def test_process_stats_reports_unknown_memory_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.perf.probe import _osinfo

    monkeypatch.setattr(_osinfo, "_mach", None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_osinfo.os, "name", "nt")

    stats = process_stats()

    assert stats["cpu_s"] is not None and stats["cpu_s"] >= 0
    assert stats["rss_mb"] is None


def test_variant_parses_a_ref_and_a_runtime() -> None:
    assert Variant.parse("origin/main") == Variant("origin/main", "local")
    assert Variant.parse("HEAD@target") == Variant("HEAD", "target")
    assert Variant.parse("HEAD@local-direct").label == "HEAD@local-direct"
    assert set(RUNTIMES) == {"local", "local-direct", "target"}
    with pytest.raises(ValueError, match="unknown runtime"):
        Variant.parse("HEAD@elsewhere")


def test_compare_table_calls_a_change_only_beyond_the_noise() -> None:
    before = [
        {"send_model_p95_ms": 200, "lag_p95_ms": 100},
        {"send_model_p95_ms": 220, "lag_p95_ms": 104},
    ]
    after = [
        {"send_model_p95_ms": 80, "lag_p95_ms": 98},
        {"send_model_p95_ms": 90, "lag_p95_ms": 103},
    ]

    table = report.compare_table("main", before, "branch", after)

    rows = {line.split(" | ")[0].strip("| "): line for line in table.splitlines()}
    assert "✅" in rows["send → model p95"]
    assert "-60%" in rows["send → model p95"]
    assert "≈" in rows["loop lag p95"]
    assert "210 ms [200–220]" in rows["send → model p95"]


def test_a_regression_beyond_a_wide_spread_is_flagged() -> None:
    before = [{"disk_mb_min": 100}]
    after = [{"disk_mb_min": 150}]

    table = report.compare_table("a", before, "b", after)

    assert "🔺" in next(line for line in table.splitlines() if "disk written" in line)


def test_progress_rows_compare_with_the_baseline(tmp_path: Path) -> None:
    progress.add_row(
        tmp_path, "main", "a" * 40, [{"send_model_p95_ms": 200, "load": 5}]
    )
    progress.add_row(
        tmp_path, "#123", "b" * 40, [{"send_model_p95_ms": 100, "load": 20}]
    )

    text = progress.render(tmp_path)

    rows = [line for line in text.splitlines() if line.startswith("| ")][1:]
    assert rows[0].startswith("| **main** `aaaaaaaaaaaa`")
    assert "100 ms (-50% ✅)" in rows[1]
    assert "20 ⚠" in rows[1]
    assert (
        json.loads((tmp_path / "results.jsonl").read_text().splitlines()[1])["name"]
        == "#123"
    )


def test_progress_renders_into_a_directory_that_does_not_exist_yet(
    tmp_path: Path,
) -> None:
    text = progress.render(tmp_path / "fresh")

    assert text.startswith("# Progress")
    assert (tmp_path / "fresh" / "PROGRESS.md").exists()


def test_a_store_without_a_manifest_has_no_loops_to_make_due(tmp_path: Path) -> None:
    assert store_gen.make_loops_due(tmp_path, seed=1) == {}


def test_smoke_flags_override_the_smoke_defaults() -> None:
    parser = perf_main.build_parser()

    defaults = parser.parse_args(["smoke"])
    tuned = parser.parse_args(["smoke", "--busy", "120", "--max-load", "8"])

    assert (defaults.busy, defaults.idle) == (80.0, 2)
    assert (tuned.busy, tuned.max_load, tuned.idle) == (120.0, 8.0, 2)


class FakeBench:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run_one(
        self, variant: Variant, placement: str, label: str
    ) -> dict[str, object]:
        self.calls.append(label)
        side_b = label.startswith("cmp-b-")
        return {
            "sha": "b" * 12 if side_b else "a" * 12,
            "send_model_p95_ms": 100 if side_b else 200,
        }


def test_compare_of_a_build_with_itself_keeps_the_two_sides_apart(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bench = FakeBench()
    args = perf_main.build_parser().parse_args([
        "compare",
        "HEAD",
        "HEAD",
        "--runs",
        "2",
        "--root",
        str(tmp_path),
        "--lock",
        str(tmp_path / "lock"),
    ])
    (tmp_path / "runs").mkdir()

    asyncio.run(perf_main.cmd_compare(bench, args))  # pyright: ignore[reportArgumentType]

    header = next(
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("| metric")
    )
    assert "HEAD aaaaaaaa (A) (n=2)" in header
    assert "HEAD bbbbbbbb (B) (n=2)" in header
    assert [c.split("-")[1] for c in bench.calls] == ["a", "b", "b", "a"]


def test_a_working_tree_is_labelled_by_its_directory(tmp_path: Path) -> None:
    tree = tmp_path / "my-branch"
    tree.mkdir()

    assert Variant.parse(str(tree)).label == "my-branch"
    assert Variant.parse(f"{tree}@target").label == "my-branch@target"


def test_a_copied_real_store_is_pointed_at_the_fake_model(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        'active_model = "real-model"\n[[providers]]\nname = "real"\napi_base = "http://127.0.0.1:9/v1"\n'
    )

    home.set_port(tmp_path, 4242)
    home.set_port(tmp_path, 4343)

    config = tomllib.loads((tmp_path / "config.toml").read_text())
    assert config["active_model"] == "perf-model"
    assert [(p["name"], p["api_base"]) for p in config["providers"]] == [
        ("real", "http://127.0.0.1:9/v1"),
        ("perf-fake", "http://127.0.0.1:4343/v1"),
    ]


def test_a_checkout_path_with_spaces_stays_one_argument(tmp_path: Path) -> None:
    tree = tmp_path / "my checkout"
    launcher = Launcher(
        Variant(str(tree)), tree, "a" * 40, python="{tree}/bin/python -X utf8"
    )

    command = launcher.command()

    assert command[:3] == [f"{tree}/bin/python", "-X", "utf8"]


def test_a_lock_held_by_a_dead_or_reused_pid_is_taken_over(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()} Thu Jan  1 00:00:00 1970")

    with machine.bench_lock("test", lock, poll=0.01):
        assert (lock / "label").read_text() == "test"
    assert not lock.exists()


class _FakeWinOSError(OSError):
    def __init__(self, message: str, winerror: int) -> None:
        super().__init__(message)
        self.winerror = winerror


def _install_fake_win_security(
    monkeypatch: pytest.MonkeyPatch,
    *,
    open_process: object,
    process_has_exited: object,
    process_created: object,
    close_handle: object,
) -> SimpleNamespace:
    import agere.app_server as app_server

    fake_win_security = SimpleNamespace(
        open_process=open_process,
        process_has_exited=process_has_exited,
        process_created=process_created,
        close_handle=close_handle,
    )
    monkeypatch.setattr(machine, "is_windows", lambda: True)
    monkeypatch.setitem(
        sys.modules, "agere.app_server._win_security", fake_win_security
    )
    monkeypatch.setattr(app_server, "_win_security", fake_win_security, raising=False)
    return fake_win_security


def test_windows_started_returns_empty_for_exited_process_and_closes_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[int] = []
    _install_fake_win_security(
        monkeypatch,
        open_process=lambda _pid: 101,
        process_has_exited=lambda _handle: True,
        process_created=lambda _handle: 999,
        close_handle=closed.append,
    )

    assert machine._started(42) == ""
    assert machine._alive("42 999") is False
    assert closed == [101, 101]


def test_windows_started_handles_invalid_parameter_and_propagates_other_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_invalid_parameter(_pid: int) -> int:
        raise _FakeWinOSError("invalid parameter", 87)

    fake_win_security = _install_fake_win_security(
        monkeypatch,
        open_process=raise_invalid_parameter,
        process_has_exited=lambda _handle: False,
        process_created=lambda _handle: 1,
        close_handle=lambda _handle: None,
    )
    assert machine._started(42) == ""
    assert machine._alive("42 1") is False

    def raise_access_denied(_pid: int) -> int:
        raise _FakeWinOSError("access denied", 5)

    monkeypatch.setattr(fake_win_security, "open_process", raise_access_denied)
    with pytest.raises(OSError, match="access denied"):
        machine._started(42)

    def raise_plain_oserror(_pid: int) -> int:
        raise OSError("unexpected error")

    monkeypatch.setattr(fake_win_security, "open_process", raise_plain_oserror)
    with pytest.raises(OSError, match="unexpected error"):
        machine._started(42)


def test_windows_pid_reuse_is_detected_and_lock_is_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[int] = []
    _install_fake_win_security(
        monkeypatch,
        open_process=lambda _pid: 202,
        process_has_exited=lambda _handle: False,
        process_created=lambda _handle: 200,
        close_handle=closed.append,
    )

    assert machine._alive(f"{os.getpid()} 100") is False
    assert machine._alive(f"{os.getpid()} 200") is True
    assert closed == [202, 202]

    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()} 100")
    with machine.bench_lock("test", lock, poll=0.01):
        assert (lock / "label").read_text() == "test"
    assert not lock.exists()
    assert len(closed) >= 4


def test_a_uv_run_interpreter_is_resolved_to_the_python_it_runs() -> None:
    command = (
        "uv",
        "run",
        "--no-project",
        "--offline",
        "--python",
        sys.executable,
        "python",
    )
    assert launch.interpreter(command) == (sys.executable,)
    assert launch.interpreter((sys.executable,)) == (sys.executable,)


@pytest.mark.parametrize(
    ("uv_bin", "resolves"),
    [
        ("uv", True),
        ("uv.exe", True),
        (r"C:\Tools\uv.exe", True),
        (r"C:\Tools\UV.EXE", True),
        ("python", False),
        (r"C:\Python312\python.exe", False),
    ],
)
def test_interpreter_resolves_uv_and_uv_exe_across_platforms(
    monkeypatch: pytest.MonkeyPatch, uv_bin: str, resolves: bool
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(stdout="noise\n/opt/venv/bin/python\n")

    monkeypatch.setattr(launch.subprocess, "run", fake_run)
    command = (uv_bin, "run", "--python", "3.12", "python")
    launch.interpreter.cache_clear()
    try:
        result = launch.interpreter(command)
    finally:
        launch.interpreter.cache_clear()

    if resolves:
        assert result == ("/opt/venv/bin/python",)
        assert len(calls) == 1
        assert calls[0][: len(command)] == list(command)
    else:
        assert result == command
        assert calls == []


def test_the_server_gets_no_secret_from_the_bench_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("LC_ALL", "C")
    launcher = Launcher(Variant("HEAD"), tmp_path, "a" * 40)

    env = launcher.env(tmp_path / "home")

    assert "GH_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert env["LC_ALL"] == "C"
    assert env["AGERE_HOME"] == str(tmp_path / "home")


def test_a_copied_real_store_loses_its_secrets(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("AGERE_API_KEY=secret\n")
    (tmp_path / "auth_mechanism.json").write_text("{}")
    (tmp_path / "config.toml").write_text(
        'active_model = "m"\n[[mcp_servers]]\nname = "x"\n[mcp_servers.headers]\n'
        'Authorization = "Bearer secret"\n[tools.bash]\npermission = "always"\n'
    )

    removed = home.scrub(tmp_path)

    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "auth_mechanism.json").exists()
    config = tomllib.loads((tmp_path / "config.toml").read_text())
    assert "mcp_servers" not in config
    assert config["tools"]["bash"]["permission"] == "always"
    assert config["active_model"] == "perf-model"
    assert "config.toml" in removed


def test_a_busy_phase_too_short_to_measure_is_refused_before_running() -> None:
    with pytest.raises(SystemExit):
        perf_main.main(["run", "HEAD", "--busy", "80"])


def test_the_short_profile_is_the_default_and_flags_override_it() -> None:
    parser = perf_main.build_parser()

    short = parser.parse_args(["run", "HEAD"])
    perf_main.apply_profile(short)
    long = parser.parse_args(["run", "HEAD", "--profile", "long", "--quiet", "60"])
    perf_main.apply_profile(long)

    assert (short.busy, short.busy_skip, short.after, short.quiet) == (
        185.0,
        60.0,
        0.0,
        0.0,
    )
    assert (long.busy, long.after, long.quiet) == (420.0, 150.0, 60.0)


def test_a_latency_change_under_30_percent_is_noise_but_cpu_is_not() -> None:
    before = [
        {"send_model_p95_ms": 100, "cpu_per_active_min": 2.0},
        {"send_model_p95_ms": 102, "cpu_per_active_min": 2.0},
    ]
    after = [
        {"send_model_p95_ms": 80, "cpu_per_active_min": 1.7},
        {"send_model_p95_ms": 82, "cpu_per_active_min": 1.7},
    ]

    table = report.compare_table("a", before, "b", after)

    rows = {line.split(" | ")[0].strip("| "): line for line in table.splitlines()}
    assert rows["send → model p95"].endswith("≈ |")
    assert rows["CPU s / active session·min"].endswith("✅ |")


def test_a_quiet_phase_without_a_restart_is_refused() -> None:
    with pytest.raises(SystemExit):
        perf_main.main(["run", "HEAD", "--quiet", "300"])


def test_runs_of_another_profile_than_the_baseline_make_no_row(tmp_path: Path) -> None:
    progress.add_row(tmp_path, "main", "a" * 40, [{"profile": "short", "load": 5}])

    with pytest.raises(
        ValueError, match="baseline was measured with the short profile"
    ):
        progress.add_row(tmp_path, "#1", "b" * 40, [{"profile": "long", "load": 5}])


def test_a_store_is_copied_when_an_apfs_clone_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "store"
    (source / "sessions").mkdir(parents=True)
    (source / "sessions" / "a.json").write_text("{}")
    monkeypatch.setattr(sys, "platform", "darwin")

    def refuse(argv: list[str], **_kwargs: object) -> None:
        raise home.subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(home.subprocess, "run", refuse)
    home.clone_tree(source, tmp_path / "copy")
    assert (tmp_path / "copy" / "sessions" / "a.json").read_text() == "{}"


def test_answers_to_server_calls_are_held_until_they_finish(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = client.AppServer(
            tag="t", command=[], env={}, cwd=tmp_path, stderr_path=tmp_path / "err"
        )
        release = asyncio.Event()

        async def answer(_channel: str, _message: object) -> None:
            await release.wait()

        server._answer = answer  # type: ignore[method-assign]
        stdout = asyncio.StreamReader()
        frame = {"channelId": "2", "message": {"id": 1, "method": "callback/call"}}
        stdout.feed_data((json.dumps(frame) + "\n").encode())
        stdout.feed_eof()
        server.process = type("Process", (), {"stdout": stdout})()  # type: ignore[assignment]
        await server._read()
        assert len(server._answers) == 1
        release.set()
        await asyncio.gather(*server._answers)
        await asyncio.sleep(0)
        assert not server._answers

    asyncio.run(scenario())


def test_metrics_compute_exposes_kids_n_peak_and_report_renders_it(
    tmp_path: Path,
) -> None:
    from scripts.perf import metrics

    (tmp_path / "meta.jsonl").write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {"event": "catalogue_ready", "tag": "A", "t": 0.0},
                {"event": "quit", "t": 150.0},
            ]
        )
        + "\n"
    )
    (tmp_path / "actors.jsonl").write_text("")
    (tmp_path / "model.jsonl").write_text("")
    (tmp_path / "user.jsonl").write_text("")
    (tmp_path / "ps.jsonl").write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {
                    "phase": "A",
                    "t": 100.0,
                    "pid": 1,
                    "cputime": "0:01.00",
                    "load": 2.0,
                    "kids_n": 2,
                },
                {
                    "phase": "A",
                    "t": 110.0,
                    "pid": 1,
                    "cputime": "0:02.00",
                    "load": 2.0,
                    "kids_n": 7,
                },
                {
                    "phase": "A",
                    "t": 120.0,
                    "pid": 1,
                    "cputime": "0:03.00",
                    "load": 2.0,
                    "kids_n": 3,
                },
            ]
        )
        + "\n"
    )

    computed = metrics.compute(tmp_path)

    assert computed["kids_n_peak"] == 7
    table = report.compare_table("a", [{"kids_n_peak": 30}], "b", [{"kids_n_peak": 3}])
    assert "peak child processes" in table
    assert "-90%" in table
