"""Command execution for untrusted repo code.

DockerSandbox: a throwaway container per command, with no network, no capabilities and a
read-only .git. Use it whenever you migrate code you do not trust.

LocalSandbox: runs next to the API as the same user, so it is NOT a security boundary. Keys are
left out of the command's env and this process is hidden from /proc, but the command can still
read the API's files and use the network. Only use it for repos you trust, or inside a
single-use container such as a Nebius Serverless Job.
"""
from __future__ import annotations

import asyncio
import ctypes
import os
import signal
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

MAX_OUTPUT = 40_000
NOT_FOUND = 127


@dataclass
class ExecResult:
    code: int
    output: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out


class Sandbox(Protocol):
    async def run(self, cmd: list[str], cwd: Path, timeout: int = 600) -> ExecResult: ...


def _clip(s: str) -> str:
    return s if len(s) <= MAX_OUTPUT else "...[truncated]...\n" + s[-MAX_OUTPUT:]


async def _exec(argv: list[str], cwd: Path, timeout: int, env: dict[str, str]) -> ExecResult:
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except FileNotFoundError:
        return ExecResult(NOT_FOUND, f"command not found: {argv[0]}")
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return ExecResult(proc.returncode or 0, _clip(out.decode(errors="replace")))
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # make/cargo leave children behind otherwise
        except ProcessLookupError:
            pass
        await proc.wait()
        return ExecResult(124, "command timed out", timed_out=True)


def hide_process() -> None:
    """Stop same-user child processes from reading this process's env and memory via /proc (Linux)."""
    if sys.platform == "linux":
        PR_SET_DUMPABLE = 4
        ctypes.CDLL(None).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)


class LocalSandbox:
    def __init__(self) -> None:
        hide_process()

    SAFE_ENV = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "CARGO_HOME",
        "RUSTUP_HOME",
        "RUSTFLAGS",
        "CC",
        "CXX",
    )

    async def run(self, cmd: list[str], cwd: Path, timeout: int = 600) -> ExecResult:
        env = {k: v for k, v in os.environ.items() if k in self.SAFE_ENV}
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["CI"] = "1"
        env["CARGO_TERM_COLOR"] = "never"
        return await _exec(cmd, cwd, timeout, env)


class DockerSandbox:
    def __init__(self, image: str = "polyglot-sandbox:latest", network: str = "none"):
        self.image, self.network = image, network

    async def run(self, cmd: list[str], cwd: Path, timeout: int = 600) -> ExecResult:
        name = f"polyglot-{uuid.uuid4().hex[:12]}"
        cwd = cwd.resolve()
        # git runs outside the container on this folder, so the repo must not edit its own .git.
        git_mount = ["-v", f"{cwd}/.git:/work/.git:ro"] if (cwd / ".git").exists() else []
        argv = [
            "docker",
            "run",
            "--rm",
            f"--name={name}",
            f"--network={self.network}",
            "--memory=4g",
            "--cpus=2",
            "--pids-limit=512",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--user={os.getuid()}:{os.getgid()}",
            "-e",
            "HOME=/tmp",
            "-e",
            "CI=1",
            "-v",
            f"{cwd}:/work",
            *git_mount,
            "-w",
            "/work",
            self.image,
            *cmd,
        ]
        res = await _exec(argv, cwd, timeout, dict(os.environ))
        if res.timed_out:  # killing the docker client does not stop the container
            await _exec(["docker", "kill", name], cwd, 30, dict(os.environ))
        return res


def make_sandbox(kind: str) -> Sandbox:
    if kind not in ("docker", "local"):
        raise ValueError(f"unknown SANDBOX {kind!r}; use docker or local")
    return DockerSandbox() if kind == "docker" else LocalSandbox()
