from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from polyglot.adapters.base import LanguageAdapter
from polyglot.config import Settings
from polyglot.events import EventBus
from polyglot.llm.client import LLM
from polyglot.models import CodeGraph, Knowledge, MigrationRequest, Plan, SignatureChange, TestSummary
from polyglot.sandbox.base import Sandbox


@dataclass
class RunContext:
    request: MigrationRequest
    root: Path
    adapter: LanguageAdapter
    target_adapter: LanguageAdapter
    sandbox: Sandbox
    llm: LLM
    bus: EventBus
    settings: Settings
    base_sha: str = ""
    graph: CodeGraph | None = None
    c_test_files: list[str] = field(default_factory=list)
    knowledge: Knowledge = field(default_factory=Knowledge)
    plan: Plan | None = None
    baseline: TestSummary = field(default_factory=TestSummary)
    file_to_step: dict[str, str] = field(default_factory=dict)
    flagged_steps: set[str] = field(default_factory=set)
    originals: dict[str, str] = field(default_factory=dict)
    rejected: dict[str, str] = field(default_factory=dict)  # Rust modules that were reverted, kept to be looked at
    signatures: list[SignatureChange] = field(default_factory=list)

    def target_path(self, rel: str) -> str:
        """Rust module a source file is translated into."""
        node = self.graph.files.get(rel) if self.graph else None
        return (node.target_path if node else "") or self.adapter.target_path(rel)

    def dependency_modules(self, files: list[str]) -> list[str]:
        """Rust modules that the modules of these source files build on."""
        own = {self.target_path(f) for f in files}
        return sorted({self.target_path(b) for a, b in (self.graph.edges if self.graph else []) if a in files} - own)
