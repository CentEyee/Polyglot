from __future__ import annotations

from pathlib import Path

from polyglot.adapters.base import LanguageAdapter
from polyglot.models import CodeGraph, FileNode, Knowledge


def build_graph(root: Path, adapter: LanguageAdapter, include_tests: bool = True) -> CodeGraph:
    files = {rel: adapter.index_file(root, rel) for rel in adapter.source_files(root)}
    if not include_tests:
        files = _without_tests(files, adapter)
    for rel, target in adapter.assign_targets(list(files)).items():
        files[rel].target_path = target
    return CodeGraph(files=files, edges=adapter.resolve_imports(files))


def _without_tests(files: dict[str, FileNode], adapter: LanguageAdapter) -> dict[str, FileNode]:
    """Drop test files, except those the real code includes. A repo of only tests is kept whole."""
    edges = adapter.resolve_imports(files)
    keep: set[str] = set()
    todo = [f for f in files if not adapter.is_test_file(f)]
    while todo:
        f = todo.pop()
        if f not in keep:
            keep.add(f)
            todo += [dep for user, dep in edges if user == f]
    return {f: n for f, n in files.items() if f in keep} or files


def mark_deprecated(graph: CodeGraph, knowledge: Knowledge) -> None:
    symbols = {bc.symbol for bc in knowledge.breaking_changes}
    for node in graph.files.values():
        node.deprecated_hits = sorted(symbols & set(node.used_names))


def summarize(graph: CodeGraph, limit: int = 120) -> str:
    hits = [n for n in graph.files.values() if n.deprecated_hits] or list(graph.files.values())
    lines = [f"files={len(graph.files)} edges={len(graph.edges)} units={len(hits)}"]
    for n in hits[:limit]:
        sigs = ", ".join(s.signature or s.name for s in n.symbols[:8]) or "(no symbols)"
        extra = f" uses {', '.join(n.deprecated_hits)}" if n.deprecated_hits else ""
        lines.append(f"- {n.path} → {n.target_path}: {sigs}{extra}")
    lines.append("include edges (dependent -> dependency):")
    for a, b in graph.edges[:80]:
        lines.append(f"  {a} -> {b}")
    return "\n".join(lines)
