"""Guards for reading and writing inside a checkout we do not trust."""
from __future__ import annotations

from pathlib import Path


def inside(root: Path, path: Path) -> bool:
    """True if path is not a symlink and really lives under root."""
    return not path.is_symlink() and path.resolve().is_relative_to(root.resolve())


def read_inside(root: Path, rel: str) -> str:
    """Contents of a regular file in the checkout, or "" if it is missing or points elsewhere."""
    path = root / rel
    if not inside(root, path) or not path.is_file():
        return ""
    return path.read_text(errors="replace")


def write_inside(root: Path, rel: str, text: str) -> None:
    path = root / rel
    if not inside(root, path):
        raise ValueError(f"refusing to write outside the checkout: {rel}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
