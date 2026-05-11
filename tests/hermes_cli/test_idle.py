import sys
import threading
from pathlib import Path
from argparse import Namespace

import pytest

from hermes_cli.idle import (
    IdleWorkLoop,
    IdleWorkLoopConfig,
    build_idle_task_script,
    build_idle_work_prompt,
    install_idle_autostart,
    uninstall_idle_autostart,
    parse_duration_seconds,
)


class FakeAgent:
    def __init__(self, *, finish_on_interrupt: bool = True):
        self.prompt = None
        self.started = threading.Event()
        self.finished = threading.Event()
        self.interrupt_messages = []
        self.finish_on_interrupt = finish_on_interrupt

    def run_conversation(self, prompt):
        self.prompt = prompt
        self.started.set()
        self.finished.wait(timeout=1.0)
        return {"final_response": "idle work complete", "messages": []}

    def interrupt(self, message):
        self.interrupt_messages.append(message)
        if self.finish_on_interrupt:
            self.finished.set()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("300", 300.0),
        ("300s", 300.0),
        ("5m", 300.0),
        ("2h", 7200.0),
    ],
)
def test_parse_duration_seconds_accepts_plain_seconds_and_suffixes(raw, expected):
    assert parse_duration_seconds(raw) == expected


def test_build_idle_work_prompt_directs_project_or_self_improvement_work(tmp_path):
    prompt = build_idle_work_prompt(workdir=str(tmp_path), user_prompt="")

    assert str(tmp_path) in prompt
    assert "continue an existing project" in prompt
    assert "self-improvement" in prompt
    assert "CEO" in prompt
    assert "proof" in prompt


def test_idle_loop_starts_one_agent_run_after_idle_threshold(tmp_path):
    agent = FakeAgent()
    agent.finished.set()
    idle_values = iter([0.0, 299.0, 300.0])

    loop = IdleWorkLoop(
        IdleWorkLoopConfig(
            after_seconds=300.0,
            poll_seconds=0.01,
            once=True,
            workdir=str(tmp_path),
            prompt="Focus on the highest leverage project.",
        ),
        idle_seconds=lambda: next(idle_values, 300.0),
        agent_factory=lambda _config, _prompt: agent,
        sleep=lambda _seconds: None,
    )

    result = loop.run()

    assert result.runs_started == 1
    assert result.completed_runs == 1
    assert result.interrupted_runs == 0
    assert agent.prompt is not None
    assert "Focus on the highest leverage project." in agent.prompt


def test_idle_loop_interrupts_running_agent_when_user_returns(tmp_path):
    agent = FakeAgent()
    idle_values = iter([300.0, 301.0, 1.0])

    loop = IdleWorkLoop(
        IdleWorkLoopConfig(
            after_seconds=300.0,
            poll_seconds=0.01,
            once=True,
            workdir=str(tmp_path),
        ),
        idle_seconds=lambda: next(idle_values, 1.0),
        agent_factory=lambda _config, _prompt: agent,
        sleep=lambda _seconds: None,
    )

    result = loop.run()

    assert result.runs_started == 1
    assert result.completed_runs == 0
    assert result.interrupted_runs == 1
    assert len(agent.interrupt_messages) == 1
    assert "User returned" in agent.interrupt_messages[0]


def test_idle_loop_records_failed_run_when_agent_creation_fails(tmp_path):
    messages = []

    def fail_factory(_config, _prompt):
        raise RuntimeError("provider not configured")

    loop = IdleWorkLoop(
        IdleWorkLoopConfig(
            after_seconds=300.0,
            poll_seconds=0.01,
            once=True,
            workdir=str(tmp_path),
        ),
        idle_seconds=lambda: 300.0,
        agent_factory=fail_factory,
        sleep=lambda _seconds: None,
        output=messages.append,
    )

    result = loop.run()

    assert result.runs_started == 1
    assert result.failed_runs == 1
    assert any("provider not configured" in message for message in messages)


def test_idle_command_is_builtin_for_plugin_discovery_fast_path():
    from hermes_cli.main import _BUILTIN_SUBCOMMANDS

    assert "idle" in _BUILTIN_SUBCOMMANDS


def test_build_idle_task_script_runs_idle_loop_from_project_root(tmp_path):
    workdir = tmp_path / "Project With Spaces"
    workdir.mkdir()
    script = build_idle_task_script(
        IdleWorkLoopConfig(
            after_seconds=300.0,
            poll_seconds=5.0,
            workdir=str(workdir),
            prompt="Improve Hermes quality",
        ),
        python_path=r"C:\Hermes\.venv\Scripts\python.exe",
        project_root=r"C:\Hermes Agent",
        hermes_home=r"C:\Users\Niku\.hermes",
    )

    assert "cd /d \"C:\\Hermes Agent\"" in script
    assert 'set "HERMES_HOME=C:\\Users\\Niku\\.hermes"' in script
    assert r"C:\Hermes\.venv\Scripts\python.exe" in script
    assert "-m hermes_cli.main idle run" in script
    assert "--after 300s" in script
    assert "--poll 5s" in script
    assert f"--workdir \"{workdir}\"" in script
    assert "--prompt \"Improve Hermes quality\"" in script


def test_install_idle_autostart_creates_onlogon_task_and_starts_it(tmp_path, monkeypatch):
    calls = []
    script_path = tmp_path / "Hermes_Idle_Work_Loop.cmd"

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("hermes_cli.idle.get_idle_task_name", lambda: "Hermes_Idle_Work_Loop")
    monkeypatch.setattr("hermes_cli.idle.get_idle_task_script_path", lambda: script_path)
    monkeypatch.setattr("hermes_cli.idle._resolve_python_path", lambda: r"C:\Hermes\.venv\Scripts\python.exe")
    monkeypatch.setattr("hermes_cli.idle._project_root", lambda: Path(r"C:\Hermes Agent"))
    monkeypatch.setattr("hermes_cli.idle._hermes_home", lambda: Path(r"C:\Users\Niku\.hermes"))
    monkeypatch.setattr("hermes_cli.idle._exec_schtasks", lambda args: calls.append(args) or (0, "", ""))

    install_idle_autostart(
        IdleWorkLoopConfig(
            after_seconds=300.0,
            poll_seconds=5.0,
            workdir=str(tmp_path),
        ),
        start_now=True,
    )

    assert script_path.exists()
    assert calls[0][:6] == ["/Create", "/F", "/SC", "ONLOGON", "/RL", "LIMITED"]
    assert "/TN" in calls[0]
    assert "Hermes_Idle_Work_Loop" in calls[0]
    assert calls[1] == ["/Run", "/TN", "Hermes_Idle_Work_Loop"]


def test_install_idle_autostart_falls_back_to_startup_folder_when_schtasks_denied(tmp_path, monkeypatch):
    calls = []
    spawned = []
    script_path = tmp_path / "Hermes_Idle_Work_Loop.cmd"
    startup_path = tmp_path / "Startup" / "Hermes_Idle_Work_Loop.cmd"

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("hermes_cli.idle.get_idle_task_name", lambda: "Hermes_Idle_Work_Loop")
    monkeypatch.setattr("hermes_cli.idle.get_idle_task_script_path", lambda: script_path)
    monkeypatch.setattr("hermes_cli.idle.get_idle_startup_entry_path", lambda: startup_path)
    monkeypatch.setattr("hermes_cli.idle._resolve_python_path", lambda: r"C:\Hermes\.venv\Scripts\python.exe")
    monkeypatch.setattr("hermes_cli.idle._project_root", lambda: Path(r"C:\Hermes Agent"))
    monkeypatch.setattr("hermes_cli.idle._hermes_home", lambda: Path(r"C:\Users\Niku\.hermes"))
    monkeypatch.setattr(
        "hermes_cli.idle._exec_schtasks",
        lambda args: calls.append(args) or (1, "", "ERROR: Access is denied."),
    )
    monkeypatch.setattr("hermes_cli.idle._spawn_idle_detached", lambda path: spawned.append(path) or 1234)

    install_idle_autostart(
        IdleWorkLoopConfig(after_seconds=300.0, poll_seconds=5.0, workdir=str(tmp_path)),
        start_now=True,
    )

    assert calls[0][:6] == ["/Create", "/F", "/SC", "ONLOGON", "/RL", "LIMITED"]
    assert startup_path.exists()
    assert str(script_path) in startup_path.read_text(encoding="utf-8")
    assert spawned == [script_path]


def test_uninstall_idle_autostart_ends_and_deletes_task(tmp_path, monkeypatch):
    calls = []
    script_path = tmp_path / "Hermes_Idle_Work_Loop.cmd"
    startup_path = tmp_path / "Startup" / "Hermes_Idle_Work_Loop.cmd"
    script_path.write_text("@echo off\r\n", encoding="utf-8")
    startup_path.parent.mkdir(parents=True)
    startup_path.write_text("@echo off\r\n", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("hermes_cli.idle.get_idle_task_name", lambda: "Hermes_Idle_Work_Loop")
    monkeypatch.setattr("hermes_cli.idle.get_idle_task_script_path", lambda: script_path)
    monkeypatch.setattr("hermes_cli.idle.get_idle_startup_entry_path", lambda: startup_path)
    monkeypatch.setattr("hermes_cli.idle.is_idle_autostart_installed", lambda: True)
    monkeypatch.setattr("hermes_cli.idle._exec_schtasks", lambda args: calls.append(args) or (0, "", ""))

    uninstall_idle_autostart()

    assert calls == [
        ["/End", "/TN", "Hermes_Idle_Work_Loop"],
        ["/Delete", "/F", "/TN", "Hermes_Idle_Work_Loop"],
    ]
    assert not script_path.exists()
    assert not startup_path.exists()
