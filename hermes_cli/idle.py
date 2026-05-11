"""Idle-triggered autonomous Hermes work loop."""

from __future__ import annotations

import concurrent.futures
import ctypes
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional


_DURATION_RE = re.compile(r"^\s*(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[smhd]?)\s*$", re.IGNORECASE)
_DURATION_MULTIPLIERS = {
    "": 1.0,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
}
_IDLE_TASK_NAME = "Hermes_Idle_Work_Loop"
_SCHTASKS_TIMEOUT_S = 15


@dataclass(frozen=True)
class IdleWorkLoopConfig:
    after_seconds: float = 300.0
    poll_seconds: float = 5.0
    once: bool = False
    workdir: Optional[str] = None
    prompt: str = ""


@dataclass
class IdleWorkLoopResult:
    runs_started: int = 0
    completed_runs: int = 0
    interrupted_runs: int = 0
    failed_runs: int = 0


def parse_duration_seconds(raw: object) -> float:
    """Parse simple durations such as ``300``, ``30s``, ``5m``, or ``2h``."""

    match = _DURATION_RE.match(str(raw or ""))
    if not match:
        raise ValueError(f"Invalid duration: {raw!r}")
    value = float(match.group("value"))
    unit = match.group("unit").lower()
    seconds = value * _DURATION_MULTIPLIERS[unit]
    if seconds <= 0:
        raise ValueError(f"Duration must be positive: {raw!r}")
    return seconds


def build_idle_work_prompt(*, workdir: Optional[str], user_prompt: str = "") -> str:
    """Build the autonomous work instruction used for idle sessions."""

    project_line = (
        f"Project/work directory: {workdir}"
        if workdir
        else "Project/work directory: not configured; inspect available Hermes context first."
    )
    focus = (user_prompt or "").strip()
    focus_section = f"\nUser focus for this idle run:\n{focus}\n" if focus else ""
    return f"""You are Hermes running in an idle work loop because the computer has been idle.

{project_line}
{focus_section}
Mission:
- First try to continue an existing project that has a clear next useful step.
- If no safe project step is available, run a self-improvement pass that improves Hermes' output quality, delivery discipline, tests, prompts, or operating memory.
- Optimize for Hermes growing toward a trustworthy CEO/operator role: better judgment, better proof, better project selection, and better handoffs.

Constraints:
- Prefer one small, reversible, testable improvement over broad speculative work.
- Do not perform externally irreversible actions, spend money, expose secrets, or send messages unless the existing project instructions explicitly require it.
- If the user returns and this run is interrupted, stop quickly and leave a concise handoff.
- Preserve user work and do not revert unrelated changes.

Required final record:
- selected_work: what you chose and why
- changes_or_noop: files changed, commands run, or why no change was safe
- proof: tests, checks, logs, or concrete evidence
- next_step: the next idle-safe action
"""


def _assert_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("idle autostart install is currently Windows-only")


def _quote_cmd_script_arg(value: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError(f"refusing to quote value containing newline: {value!r}")
    if not value:
        return '""'
    if not re.search(r'[ \t"]', value):
        return value
    return '"' + value.replace('"', '""') + '"'


def _quote_schtasks_arg(value: str) -> str:
    if not re.search(r'[ \t"]', value):
        return value
    return '"' + value.replace('"', '\\"') + '"'


def _format_duration_arg(seconds: float) -> str:
    if float(seconds).is_integer():
        return f"{int(seconds)}s"
    return f"{seconds:g}s"


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home

    return Path(get_hermes_home()).resolve()


def _sanitize_filename(value: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)


def get_idle_task_name() -> str:
    try:
        from hermes_cli.gateway import _profile_suffix

        suffix = _profile_suffix()
    except Exception:
        suffix = ""
    return f"{_IDLE_TASK_NAME}_{suffix}" if suffix else _IDLE_TASK_NAME


def get_idle_task_script_path() -> Path:
    script_dir = _hermes_home() / "idle-service"
    script_dir.mkdir(parents=True, exist_ok=True)
    return script_dir / f"{_sanitize_filename(get_idle_task_name())}.cmd"


def _startup_dir() -> Path:
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    userprofile = os.environ.get("USERPROFILE", "").strip() or os.environ.get("HOME", "").strip()
    if not userprofile:
        raise RuntimeError("neither APPDATA nor USERPROFILE is set; cannot resolve Startup folder")
    return (
        Path(userprofile)
        / "AppData"
        / "Roaming"
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / "Startup"
    )


def get_idle_startup_entry_path() -> Path:
    return _startup_dir() / f"{_sanitize_filename(get_idle_task_name())}.cmd"


def _resolve_python_path() -> str:
    return str(Path(sys.executable).resolve())


def build_idle_task_script(
    config: IdleWorkLoopConfig,
    *,
    python_path: str,
    project_root: str,
    hermes_home: str,
) -> str:
    """Build the Windows .cmd wrapper run by Task Scheduler."""

    lines = [
        "@echo off",
        "rem Hermes idle work loop",
        f"cd /d {_quote_cmd_script_arg(project_root)}",
        f'set "HERMES_HOME={hermes_home}"',
        'set "PYTHONIOENCODING=utf-8"',
        'set "HERMES_IDLE_DETACHED=1"',
    ]
    argv = [
        python_path,
        "-m",
        "hermes_cli.main",
        "idle",
        "run",
        "--after",
        _format_duration_arg(config.after_seconds),
        "--poll",
        _format_duration_arg(config.poll_seconds),
    ]
    if config.workdir:
        argv.extend(["--workdir", config.workdir])
    if config.prompt:
        argv.extend(["--prompt", config.prompt])
    lines.append(" ".join(_quote_cmd_script_arg(arg) for arg in argv))
    return "\r\n".join(lines) + "\r\n"


def _exec_schtasks(args: list[str]) -> tuple[int, str, str]:
    _assert_windows()
    schtasks = shutil.which("schtasks")
    if schtasks is None:
        return (1, "", "schtasks.exe not found on PATH")
    try:
        proc = subprocess.run(
            [schtasks, *args],
            capture_output=True,
            text=True,
            timeout=_SCHTASKS_TIMEOUT_S,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        return (proc.returncode, proc.stdout or "", proc.stderr or "")
    except subprocess.TimeoutExpired:
        return (124, "", f"schtasks timed out after {_SCHTASKS_TIMEOUT_S}s")
    except OSError as exc:
        return (1, "", f"schtasks invocation failed: {exc}")


def _build_startup_launcher(script_path: Path) -> str:
    return "\r\n".join(
        [
            "@echo off",
            "rem Hermes idle work loop Startup launcher",
            f'start "" /min cmd.exe /d /c {_quote_cmd_script_arg(str(script_path))}',
        ]
    ) + "\r\n"


def _write_idle_task_script(config: IdleWorkLoopConfig) -> Path:
    script_path = get_idle_task_script_path()
    script_path.write_text(
        build_idle_task_script(
            config,
            python_path=_resolve_python_path(),
            project_root=str(_project_root()),
            hermes_home=str(_hermes_home()),
        ),
        encoding="utf-8",
        newline="",
    )
    return script_path


def _install_startup_entry(script_path: Path) -> Path:
    startup_entry = get_idle_startup_entry_path()
    startup_entry.parent.mkdir(parents=True, exist_ok=True)
    startup_entry.write_text(_build_startup_launcher(script_path), encoding="utf-8", newline="")
    return startup_entry


def _spawn_idle_detached(script_path: Path) -> int:
    proc = subprocess.Popen(
        ["cmd.exe", "/d", "/c", str(script_path)],
        creationflags=0x00000008 | 0x08000000,  # DETACHED_PROCESS | CREATE_NO_WINDOW
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.pid


def install_idle_autostart(config: IdleWorkLoopConfig, *, start_now: bool = True) -> None:
    """Install the idle work loop as a Windows logon Scheduled Task."""

    _assert_windows()
    task_name = get_idle_task_name()
    script_path = _write_idle_task_script(config)
    code, out, err = _exec_schtasks(
        [
            "/Create",
            "/F",
            "/SC",
            "ONLOGON",
            "/RL",
            "LIMITED",
            "/TN",
            task_name,
            "/TR",
            _quote_schtasks_arg(str(script_path)),
        ]
    )
    if code != 0:
        detail = (err or out or "").strip()
        startup_entry = _install_startup_entry(script_path)
        print(f"Scheduled Task install failed ({detail}); installed Startup fallback instead.")
        print(f"  Startup entry: {startup_entry}")
        print(f"  Task script: {script_path}")
        if start_now:
            pid = _spawn_idle_detached(script_path)
            print(f"Started idle work loop directly (PID {pid}).")
        return
    print(f"Installed idle Scheduled Task: {task_name}")
    print(f"  Task script: {script_path}")

    if start_now:
        run_code, run_out, run_err = _exec_schtasks(["/Run", "/TN", task_name])
        if run_code != 0:
            detail = (run_err or run_out or "").strip()
            raise RuntimeError(f"Idle Scheduled Task was installed but did not start: {detail}")
        print("Started idle work loop.")


def is_idle_autostart_installed() -> bool:
    _assert_windows()
    code, _out, _err = _exec_schtasks(["/Query", "/TN", get_idle_task_name()])
    return code == 0 or get_idle_startup_entry_path().exists()


def uninstall_idle_autostart() -> None:
    """Remove the Windows logon Scheduled Task for the idle work loop."""

    _assert_windows()
    task_name = get_idle_task_name()
    if is_idle_autostart_installed():
        _exec_schtasks(["/End", "/TN", task_name])
        code, out, err = _exec_schtasks(["/Delete", "/F", "/TN", task_name])
        if code != 0:
            detail = (err or out or "").strip()
            if detail and "not found" not in detail.lower():
                print(f"Scheduled Task delete skipped or failed: {detail}")
        print(f"Removed idle Scheduled Task: {task_name}")

    for path in (get_idle_startup_entry_path(), get_idle_task_script_path()):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def print_idle_autostart_status() -> None:
    _assert_windows()
    task_name = get_idle_task_name()
    if is_idle_autostart_installed():
        print(f"Idle autostart installed: {task_name}")
        print(f"  Task script: {get_idle_task_script_path()}")
        if get_idle_startup_entry_path().exists():
            print(f"  Startup entry: {get_idle_startup_entry_path()}")
    else:
        print("Idle autostart is not installed.")
        print("  Install with: hermes idle install --after 5m")


def _windows_idle_seconds() -> float:
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint),
            ("dwTime", ctypes.c_uint),
        ]

    last_input = LASTINPUTINFO()
    last_input.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(last_input)):  # type: ignore[attr-defined]
        raise OSError("GetLastInputInfo failed")
    tick_count = ctypes.windll.kernel32.GetTickCount()  # type: ignore[attr-defined]
    elapsed_ms = (int(tick_count) - int(last_input.dwTime)) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


def _macos_idle_seconds() -> float:
    output = subprocess.check_output(
        ["ioreg", "-c", "IOHIDSystem"],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=2,
    )
    match = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', output)
    if not match:
        raise OSError("HIDIdleTime not found in ioreg output")
    return int(match.group(1)) / 1_000_000_000.0


def _linux_idle_seconds() -> float:
    xprintidle = shutil.which("xprintidle")
    if xprintidle:
        output = subprocess.check_output(
            [xprintidle],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return float(output.strip()) / 1000.0
    raise OSError("No supported Linux idle detector found; install xprintidle or pass a custom idle sensor")


def get_system_idle_seconds() -> float:
    """Return seconds since the last keyboard/mouse input on supported desktops."""

    if sys.platform == "win32":
        return _windows_idle_seconds()
    if sys.platform == "darwin":
        return _macos_idle_seconds()
    return _linux_idle_seconds()


@contextmanager
def _temporary_terminal_cwd(workdir: Optional[str]):
    if not workdir:
        yield
        return

    prior = os.environ.get("TERMINAL_CWD")
    os.environ["TERMINAL_CWD"] = workdir
    try:
        yield
    finally:
        if prior is None:
            os.environ.pop("TERMINAL_CWD", None)
        else:
            os.environ["TERMINAL_CWD"] = prior


def _load_dotenv_for_profile() -> None:
    from dotenv import load_dotenv
    from hermes_constants import get_hermes_home

    env_path = get_hermes_home() / ".env"
    try:
        load_dotenv(str(env_path), override=True, encoding="utf-8")
    except UnicodeDecodeError:
        load_dotenv(str(env_path), override=True, encoding="latin-1")


def _default_agent_factory(config: IdleWorkLoopConfig, _prompt: str):
    _load_dotenv_for_profile()

    from hermes_cli.config import load_config
    from hermes_cli.runtime_provider import resolve_runtime_provider, format_runtime_provider_error
    from hermes_cli.auth import AuthError
    from hermes_constants import parse_reasoning_effort
    from run_agent import AIAgent

    cfg = load_config()
    model_cfg = cfg.get("model", {})
    model = ""
    if isinstance(model_cfg, str):
        model = model_cfg
    elif isinstance(model_cfg, dict):
        model = model_cfg.get("default", "") or ""

    try:
        runtime = resolve_runtime_provider()
    except AuthError as exc:
        raise RuntimeError(format_runtime_provider_error(exc)) from exc
    except Exception as exc:
        raise RuntimeError(format_runtime_provider_error(exc)) from exc

    try:
        from tools.mcp_tool import discover_mcp_tools

        discover_mcp_tools()
    except Exception:
        pass

    session_db = None
    try:
        from hermes_state import SessionDB

        session_db = SessionDB()
    except Exception:
        pass

    agent_cfg = cfg.get("agent", {}) if isinstance(cfg.get("agent", {}), dict) else {}
    max_iterations = agent_cfg.get("max_turns") or cfg.get("max_turns") or 90
    reasoning_config = parse_reasoning_effort(str(agent_cfg.get("reasoning_effort", "")).strip())
    pr = cfg.get("provider_routing", {}) if isinstance(cfg.get("provider_routing", {}), dict) else {}
    fallback_model = cfg.get("fallback_providers") or cfg.get("fallback_model") or None

    credential_pool = None
    runtime_provider = str(runtime.get("provider") or "").strip().lower()
    if runtime_provider:
        try:
            from agent.credential_pool import load_pool

            pool = load_pool(runtime_provider)
            if pool.has_credentials():
                credential_pool = pool
        except Exception:
            pass

    return AIAgent(
        model=model,
        api_key=runtime.get("api_key"),
        base_url=runtime.get("base_url"),
        provider=runtime.get("provider"),
        api_mode=runtime.get("api_mode"),
        acp_command=runtime.get("command"),
        acp_args=runtime.get("args"),
        max_iterations=max_iterations,
        reasoning_config=reasoning_config,
        fallback_model=fallback_model,
        credential_pool=credential_pool,
        providers_allowed=pr.get("only"),
        providers_ignored=pr.get("ignore"),
        providers_order=pr.get("order"),
        provider_sort=pr.get("sort"),
        openrouter_min_coding_score=(cfg.get("openrouter") or {}).get("min_coding_score"),
        disabled_toolsets=["cronjob", "messaging", "clarify"],
        quiet_mode=True,
        skip_context_files=not bool(config.workdir),
        load_soul_identity=True,
        skip_memory=False,
        platform="idle",
        session_id=f"idle_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}",
        session_db=session_db,
    )


class IdleWorkLoop:
    """Poll desktop idleness, run one Hermes agent at a time, interrupt on return."""

    def __init__(
        self,
        config: IdleWorkLoopConfig,
        *,
        idle_seconds: Callable[[], float] = get_system_idle_seconds,
        agent_factory: Callable[[IdleWorkLoopConfig, str], object] = _default_agent_factory,
        sleep: Callable[[float], None] = time.sleep,
        output: Callable[[str], None] = print,
    ):
        self.config = config
        self._idle_seconds = idle_seconds
        self._agent_factory = agent_factory
        self._sleep = sleep
        self._output = output

    def run(self) -> IdleWorkLoopResult:
        result = IdleWorkLoopResult()
        while True:
            self._wait_until_idle()
            result.runs_started += 1
            try:
                outcome = self._run_agent_once()
            except Exception as exc:
                self._output(f"Idle work loop run failed: {exc}")
                outcome = "failed"
            if outcome == "completed":
                result.completed_runs += 1
            elif outcome == "interrupted":
                result.interrupted_runs += 1
            else:
                result.failed_runs += 1

            if self.config.once:
                return result

    def _wait_until_idle(self) -> None:
        while True:
            idle_for = self._idle_seconds()
            if idle_for >= self.config.after_seconds:
                return
            self._sleep(self.config.poll_seconds)

    def _run_agent_once(self) -> str:
        prompt = build_idle_work_prompt(workdir=self.config.workdir, user_prompt=self.config.prompt)
        interrupted = False
        interrupt_message = "User returned; idle work loop is pausing so interactive use stays responsive."

        with _temporary_terminal_cwd(self.config.workdir):
            agent = self._agent_factory(self.config, prompt)
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(agent.run_conversation, prompt)
                while True:
                    done, _ = concurrent.futures.wait({future}, timeout=self.config.poll_seconds)
                    if done:
                        if interrupted:
                            try:
                                future.result()
                            except Exception:
                                pass
                            return "interrupted"
                        future.result()
                        return "completed"

                    if self._idle_seconds() < self.config.after_seconds and not interrupted:
                        interrupted = True
                        if hasattr(agent, "interrupt"):
                            agent.interrupt(interrupt_message)
                        else:
                            self._output("Idle work loop: user returned, but agent has no interrupt method.")


def _normalize_workdir(raw: Optional[str]) -> str:
    path = Path(raw or os.getcwd()).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"Workdir does not exist or is not a directory: {path}")
    return str(path)


def idle_command(args) -> int:
    subcmd = getattr(args, "idle_command", None)
    if subcmd not in {None, "run", "install", "uninstall", "status"}:
        print(f"Unknown idle command: {subcmd}")
        return 1

    if subcmd == "uninstall":
        try:
            uninstall_idle_autostart()
        except RuntimeError as exc:
            print(str(exc))
            return 1
        return 0

    if subcmd == "status":
        try:
            print_idle_autostart_status()
        except RuntimeError as exc:
            print(str(exc))
            return 1
        return 0

    try:
        config = IdleWorkLoopConfig(
            after_seconds=parse_duration_seconds(getattr(args, "after", "5m")),
            poll_seconds=parse_duration_seconds(getattr(args, "poll", "5s")),
            once=bool(getattr(args, "once", False)),
            workdir=_normalize_workdir(getattr(args, "workdir", None)),
            prompt=getattr(args, "prompt", "") or "",
        )
    except ValueError as exc:
        print(f"Invalid idle configuration: {exc}")
        return 1

    if subcmd == "install":
        try:
            install_idle_autostart(
                config,
                start_now=not bool(getattr(args, "no_start", False)),
            )
        except RuntimeError as exc:
            print(str(exc))
            return 1
        return 0

    print(
        "Hermes idle work loop armed: "
        f"after={int(config.after_seconds)}s poll={config.poll_seconds:g}s workdir={config.workdir}"
    )
    result = IdleWorkLoop(config).run()
    if result.failed_runs:
        return 1
    return 0
