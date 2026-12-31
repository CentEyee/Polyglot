"""Branch, push and open a PR. The GitHub token is used only here, never inside the sandbox."""
from __future__ import annotations

import base64
import re
import tempfile
from pathlib import Path

import httpx

from polyglot.vcs import repo as git


def parse_repo(repo_url: str) -> tuple[str, str]:
    m = re.search(r"github\.com[/:]([\w-]+)/([\w.-]+?)(?:\.git)?/?$", repo_url)
    if not m:
        raise ValueError("PR creation supports github.com repos")
    return m.group(1), m.group(2)


async def open_pull_request(root: Path, repo_url: str, base: str, branch: str, title: str, body: str, token: str) -> str:
    owner, name = parse_repo(repo_url)
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    auth = {  # passed by env so the token is in no argv, URL or error message
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
    }
    await git.git(root, "checkout", "-B", branch)
    with tempfile.TemporaryDirectory(prefix="polyglot-push-") as tmp:
        # Push from a fresh bare clone: repo code ran in `root` and may have edited its .git/config.
        await git.git(Path(tmp), "clone", "--bare", "--no-local", "--single-branch", "--branch", branch,
                      str(root.resolve()), "push.git")
        await git.git(Path(tmp) / "push.git", "push", f"https://github.com/{owner}/{name}.git",
                      f"HEAD:refs/heads/{branch}", env=auth)
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            f"https://api.github.com/repos/{owner}/{name}/pulls",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            json={"title": title[:250], "head": branch, "base": base, "body": body},
        )
        r.raise_for_status()
        return r.json()["html_url"]
