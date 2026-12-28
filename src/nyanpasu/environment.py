from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from nyanpasu.task_control_client import CONTROL_FILE_ENV

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nyanpasu.config import EnvCommand, ProcessConfig


def resolve_env_value(source: str | EnvCommand, *, name: str, cwd: Path, env: Mapping[str, str]) -> str:
    if isinstance(source, str):
        return source
    try:
        result = subprocess.run(
            source.cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"{name}: command timed out after 10 seconds") from None
    except OSError as exc:
        raise ValueError(f"{name}: could not start command ({type(exc).__name__})") from None
    if result.returncode:
        raise ValueError(f"{name}: command exited with status {result.returncode}")
    try:
        value = result.stdout.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        raise ValueError(f"{name}: command output is not UTF-8") from None
    if not value or "\0" in value:
        raise ValueError(f"{name}: command output must be nonempty and contain no NUL")
    return value


COMMON_ENV = frozenset(
    {
        "ALL_PROXY",
        "HOME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "LANG",
        "LC_ALL",
        "LOGNAME",
        "NO_PROXY",
        "PATH",
        "SHELL",
        "TERM",
        "TMPDIR",
        "USER",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "all_proxy",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)
HOME_KEY = {"codex": "CODEX_HOME", "claude-code": "CLAUDE_CONFIG_DIR", "agy": "HOME"}


def process_env(
    config: ProcessConfig, *, cwd: Path, backend: str, only: set[str] | None = None, control_file: Path | None = None
) -> dict[str, str]:
    inherited = dict(os.environ)
    home_key = HOME_KEY[backend]
    allowed = COMMON_ENV | {home_key} | set(config.pass_env)
    if backend == "codex":
        allowed |= {"CODEX_NETWORK_ALLOW_LOCAL_BINDING", "CODEX_NETWORK_PROXY_ACTIVE"}
    if only is not None:
        allowed &= only
    env = {key: value for key in allowed if (value := inherited.get(key))}
    for key, source in config.env.items():
        if only is None or key in only:
            env[key] = resolve_env_value(source, name=f"{backend}.env.{key}", cwd=cwd, env=inherited)
    # A resumed session keeps the same command. Only this turn's process gets its live capability.
    env.pop(CONTROL_FILE_ENV, None)
    if control_file is not None:
        env[CONTROL_FILE_ENV] = str(control_file)
    # The CLI runs in task worktrees; history readers must use the same home.
    if home_key in env:
        env[home_key] = str(Path(env[home_key]).expanduser().resolve())
    return {
        key: value
        for key, value in env.items()
        if key not in {"NYANPASU_HOME", "NYANPASU_TOKEN"} and not key.startswith("NYANPASU__")
    }


def codex_home(env: Mapping[str, str]) -> Path:
    return Path(env.get("CODEX_HOME") or Path(env.get("HOME", str(Path.home()))) / ".codex")


def claude_projects(env: Mapping[str, str]) -> Path:
    return Path(env.get("CLAUDE_CONFIG_DIR", str(Path(env.get("HOME", str(Path.home()))) / ".claude"))) / "projects"


def agy_home(env: Mapping[str, str]) -> Path:
    return Path(env.get("HOME") or Path.home()) / ".gemini" / "antigravity-cli"
