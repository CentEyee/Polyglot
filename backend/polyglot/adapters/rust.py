"""Rust target adapter: cargo test parsing, module/fn indexing, syntax guard."""
from __future__ import annotations

import re
from pathlib import Path

from polyglot.adapters.base import LanguageAdapter
from polyglot.models import Failure, FileNode, Symbol, TestSummary
from polyglot.paths import inside

FN = re.compile(
    r"""^\s*(?:pub(?:\([^)]*\))?\s+)?(?:(?:default|const|async|unsafe|extern(?:\s+"[^"]*")?)\s+)*"""
    r"""fn\s+(\w+)\s*(?:<[^({]*>)?\s*(\([^)]*\))?""",
    re.M,
)
STRUCT = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|union)\s+(\w+)", re.M)
USE = re.compile(r"^\s*use\s+([^;]+);", re.M)
UNSAFE = re.compile(r"\bunsafe\b")
TEST_FAIL = re.compile(r"^test\s+(.+?)\s+\.\.\.\s+FAILED", re.M)
TEST_OK = re.compile(r"^test\s+(.+?)\s+\.\.\.\s+ok", re.M)
SUMMARY = re.compile(r"test result:.*?(\d+) passed;\s*(\d+) failed")
ITEM = re.compile(r"\b(?:fn|struct|enum|union|mod|const|static|type|trait|impl|use)\s|\bmacro_rules!")
# Text where braces are not code: comments, raw strings, strings, char literals (but not lifetimes).
NOISE = re.compile(
    r"""//[^\n]*|/\*.*?\*/|\bb?r(\#*)".*?"\1|"(?:\\.|[^"\\])*"|'(?:\\(?:x[0-9a-fA-F]{2}|u\{[^}]*\}|.)|[^\\'\n])'""",
    re.S,
)


class RustAdapter(LanguageAdapter):
    key = "rust"
    extensions = (".rs",)
    manifests = ("Cargo.toml", "rust-port/Cargo.toml")

    def source_files(self, root: Path):
        out = []
        for p in root.rglob("*.rs"):
            rel = p.relative_to(root)
            if "target" in rel.parts or not inside(root, p):
                continue
            out.append(rel.as_posix())
        return sorted(out)

    def index_source(self, source: str, rel: str) -> FileNode:
        symbols: list[Symbol] = []
        for m in STRUCT.finditer(source):
            kind = "enum" if "enum" in m.group(0) else "struct"
            symbols.append(Symbol(name=m.group(1), kind=kind, line=source[: m.start()].count("\n") + 1,
                                  signature=m.group(0).strip()))
        for m in FN.finditer(source):
            symbols.append(Symbol(name=m.group(1), kind="function", line=source[: m.start()].count("\n") + 1,
                                  signature=f"fn {m.group(1)}{m.group(2) or ''}"))
        uses = [u.strip() for u in USE.findall(source)]
        used = sorted({s.name for s in symbols})
        return FileNode(path=rel, language="rust", imports=uses, symbols=symbols, used_names=used, target_path=rel)

    def resolve_imports(self, files: dict[str, FileNode]) -> list[tuple[str, str]]:
        edges = []
        mods = {Path(p).stem: p for p in files}
        for path, node in files.items():
            for u in node.imports:
                name = u.split("::")[0].split(" as ")[0].strip()
                if name in mods and mods[name] != path:
                    edges.append((path, mods[name]))
        return edges

    def check_syntax(self, source: str, rel: str) -> list[str]:
        depth = 0
        source = NOISE.sub(" ", source)
        for ch in source:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth < 0:
                    return [f"{rel}: unmatched closing brace"]
        if depth != 0:
            return [f"{rel}: unmatched braces (depth {depth})"]
        if not ITEM.search(source) and "Cargo.toml" not in rel:
            return [f"{rel}: generated Rust looks empty"]
        return []

    def test_command(self) -> list[str]:
        return ["cargo", "test", "--manifest-path", "rust-port/Cargo.toml", "--color", "never"]

    def parse_test_output(self, output: str, root: Path) -> tuple[TestSummary, list[Failure]]:
        ok_names = TEST_OK.findall(output)
        fail_names = TEST_FAIL.findall(output)
        failures = [
            Failure(id=n, message=f"test {n} FAILED", files=_files_for_test(n, output, root), trace=output[-4000:])
            for n in fail_names
        ]
        compile_errors = [ln for ln in output.splitlines() if "error[" in ln or ln.strip().startswith("error:")]
        if compile_errors and not failures:
            failures.append(Failure(
                id="cargo-build",
                message=compile_errors[0],
                files=_files_with_errors(output, root),
                trace=output[-4000:],
            ))
        # cargo prints one summary per target: unit tests, integration tests, doc tests.
        totals = SUMMARY.findall(output)
        passed = sum(int(p) for p, _ in totals) if totals else len(ok_names)
        failed = max(sum(int(f) for _, f in totals), len(fail_names))
        errors = 1 if compile_errors and failed == 0 and not totals else 0
        # A crate that runs no tests has not been verified.
        ok = failed == 0 and errors == 0 and passed > 0
        return TestSummary(passed=passed, failed=failed, errors=errors, ok=ok,
                           failing_ids=[f.id for f in failures]), failures


def count_unsafe(root: Path) -> int:
    n = 0
    port = root / "rust-port"
    if not port.exists():
        return 0
    for p in port.rglob("*.rs"):
        if "target" in p.relative_to(root).parts or not inside(root, p):
            continue
        n += len(UNSAFE.findall(p.read_text(errors="replace")))
    return n


def _existing(paths: list[str], root: Path) -> list[str]:
    """cargo prints paths relative to the crate; return the ones that exist, relative to the repo."""
    rels = [p if p.startswith("rust-port/") else f"rust-port/{p}" for p in paths]
    return [r for r in dict.fromkeys(rels) if (root / r).is_file()]


def _files_with_errors(output: str, root: Path) -> list[str]:
    """Files rustc reports an error in. Warnings, and the notes under an error, name innocent files."""
    paths = []
    in_error = False
    for line in output.splitlines():
        if re.match(r"(error|warning)\b", line):
            in_error = line.startswith("error")
        elif in_error and (m := re.match(r"\s*--> (\S+\.rs):\d+", line)):
            paths.append(m.group(1))
            in_error = False
    return _existing(paths, root)


def _files_for_test(name: str, output: str, root: Path) -> list[str]:
    """The module a failing test belongs to, plus wherever it panicked."""
    doc = re.match(r"(\S+\.rs) - ", name)
    paths = [doc.group(1) if doc else f"src/{name.split('::')[0]}.rs"]
    section = output.partition(f"---- {name} stdout ----")[2].split("\n---- ")[0]
    paths += re.findall(r"panicked at (\S+\.rs):\d+", section)
    return _existing(paths, root)
