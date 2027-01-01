"""The C project's own tests, matched to the module they exercise.

They know the edge cases the authors cared about, which tests invented by a model tend to miss.
"""
from __future__ import annotations

import re

from polyglot.context import RunContext
from polyglot.paths import read_inside

MAX_CHARS = 24_000  # per module, roughly 7k tokens
PORTED = re.compile(r"#\[test\]\s*(?:#\[[^\]]*\]\s*)*(?:pub\s+)?fn\s+(c_\w+)")


def find_test_files(ctx: RunContext) -> list[str]:
    """Test files that are not themselves being translated."""
    return [f for f in ctx.adapter.source_files(ctx.root)
            if f not in ctx.graph.files and ctx.adapter.is_test_file(f)]


def c_tests_for(ctx: RunContext, files: list[str]) -> str:
    """C test code that uses anything declared in `files`, most relevant first. Empty if there is none."""
    names = {s.name for f in files if f in ctx.graph.files for s in ctx.graph.files[f].symbols} - {"main"}
    found = []
    for path in ctx.c_test_files:
        text = read_inside(ctx.root, path)
        used = names & set(re.findall(r"\w+", text))
        # A test's own helper can share a name with the module, such as "handler" in both.
        hits = len([n for n in used if not re.search(rf"\b{re.escape(n)}\s*\([^;{{}}]*\)\s*\{{", text)])
        if hits:
            found.append((-hits, path, text))
    blobs, room = [], MAX_CHARS
    for _, path, text in sorted(found):
        if len(text) > room:  # keep whole functions only
            text = text[: text.rfind("\n}\n", 0, room) + 3] if "\n}\n" in text[:room] else ""
        if text:
            blobs.append(f"--- {path} ---\n```c\n{text}```")
            room -= len(text)
    return "\n\n".join(blobs)


def ported_tests(rust: str) -> set[str]:
    return set(PORTED.findall(rust))
