"""Thin async git wrapper. Git is the source of truth for diffs, per-step commits and revert."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from polyglot.config import SECRET_ENV


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in SECRET_ENV}
    return {**env, "GIT_TERMINAL_PROMPT": "0", **(extra or {})}


async def git(root: Path, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    """Run git in a checkout whose own config and hooks may be hostile, without our API keys in its env."""
    proc = await asyncio.create_subprocess_exec(
        "git", "-c", "user.name=PolyGlot Refactor", "-c", "user.email=bot@polyglot.invalid",
        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args,
        cwd=str(root), env=git_env(env), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await proc.communicate()
    text = out.decode(errors="replace")
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {text}")
    return text


async def head(root: Path) -> str:
    return (await git(root, "rev-parse", "HEAD")).strip()


async def commit_paths(root: Path, paths: list[str], message: str) -> str | None:
    """Commit the current state of paths, including files that were deleted."""
    known = [p for p in paths if (root / p).exists() or (await git(root, "ls-files", "--", p)).strip()]
    if not known:
        return None
    await git(root, "add", "-A", "-f", "--", *known)
    if not (await git(root, "diff", "--cached", "--name-only")).strip():
        return None
    await git(root, "commit", "-m", message)
    return await head(root)


async def restore_paths(root: Path, paths: list[str], sha: str) -> None:
    tracked = []
    for p in paths:
        # new files (rust-port/*) were not in base_sha — delete them instead of checkout
        probe = await git(root, "ls-tree", "-r", "--name-only", sha, "--", p, check=False)
        if probe.strip():
            tracked.append(p)
        else:
            fp = root / p
            if fp.exists() and fp.is_file():
                fp.unlink()
    if tracked:
        await git(root, "checkout", sha, "--", *tracked)


async def diff(root: Path, base_sha: str) -> str:
    return await git(root, "diff", f"{base_sha}..HEAD")


async def changed_files(root: Path, base_sha: str) -> list[str]:
    out = await git(root, "diff", "--name-only", f"{base_sha}..HEAD")
    return [l for l in out.splitlines() if l]
