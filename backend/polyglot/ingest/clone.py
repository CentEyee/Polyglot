from __future__ import annotations

import shutil
from pathlib import Path

from polyglot.vcs import repo as git


async def clone_repo(repo_url: str, ref: str, dest: Path) -> Path:
    """Shallow-clone into dest. Local paths work too (tests, the bundled example)."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    local = Path(repo_url)
    if local.is_dir() and not (local / ".git").exists() and not (local / "HEAD").exists():
        # A plain folder, such as examples/c-satadd inside this repo: snapshot it into a new repo.
        shutil.copytree(local, dest, symlinks=True)
        await git.git(dest, "init", "-q")
        await git.git(dest, "add", "-A")
        await git.git(dest, "commit", "-q", "--allow-empty", "-m", "import")
        return dest

    if local.exists():
        repo_url = str(local.resolve())  # git runs from another folder
    args = ["clone", "--depth", "1"]
    if ref and "://" in repo_url:
        args += ["--branch", ref]
    try:
        await git.git(dest.parent, *args, "--", repo_url, str(dest.resolve()))
    except RuntimeError as e:
        if "Remote branch" in str(e):
            raise ValueError(f"branch {ref!r} does not exist in this repo; leave it empty to use the default") from e
        raise
    return dest
