"""One test per bug that once shipped, so none of them can come back quietly."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import polyglot.orchestrator as orchestrator
from polyglot.api.main import _collect_code
from polyglot.adapters.cpp import CppAdapter
from polyglot.adapters.rust import RustAdapter
from polyglot.analysis.c_tests import MAX_CHARS, find_test_files, ported_tests, c_tests_for
from polyglot.analysis.graph import build_graph
from polyglot.config import Settings
from polyglot.context import RunContext
from polyglot.events import EventBus
from polyglot.executor.worker import migrate_unit
from polyglot.ingest.clone import clone_repo
from polyglot.llm.client import Tier, extract_code, extract_json
from polyglot.models import Failure, MigrationRequest, Plan, PlanStep
from polyglot.planner.dag import validate_and_repair
from polyglot.sandbox.base import ExecResult, LocalSandbox
from polyglot.verify.loop import _repair_file, original_sources
from polyglot.store import load_events, load_report
from polyglot.vcs import pr
from tests.fakes import OkSandbox, ScriptedLLM

ROOT = Path(__file__).resolve().parents[2]


def make_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    r = tmp_path / "origin"
    for name, text in files.items():
        (r / name).parent.mkdir(parents=True, exist_ok=True)
        (r / name).write_text(text)
    for c in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", *c], cwd=r, check=True)
    return r


def settings(tmp_path: Path, **kw) -> Settings:
    return Settings(_env_file=None, workdir=str(tmp_path / "work"), nebius_api_key="x", tavily_api_key="", **kw)


def scripted(steps: list[dict]) -> ScriptedLLM:
    n = 0

    def handler(tier, system, user):
        nonlocal n
        if "planning" in system:
            return json.dumps({"summary": "s", "steps": steps})
        n += 1
        return f"```rust\npub fn a() {{}}\npub fn b() {{}}\npub fn c() {{}}\n// {n}\n```"

    return ScriptedLLM(handler)


class CargoSandbox(OkSandbox):
    """cargo test prints whatever `result(root)` says."""

    def __init__(self, result):
        self.result = result

    async def run(self, cmd, cwd, timeout=600):
        if cmd[:2] == ["cargo", "test"]:
            return self.result(cwd)
        return await super().run(cmd, cwd, timeout)


async def test_revert_is_committed_and_takes_dependents_not_dependencies(tmp_path):
    repo = make_repo(tmp_path, {
        "a.h": "int a(void);\n", "a.c": '#include "a.h"\nint a(void) { return 1; }\n',
        "b.h": '#include "a.h"\nint b(void);\n', "b.c": '#include "b.h"\nint b(void) { return a(); }\n',
        "c.c": '#include "b.h"\nint c(void) { return b(); }\n',
    })
    steps = [{"id": "A", "title": "A", "files": ["a.h", "a.c"]}, {"id": "B", "title": "B", "files": ["b.h", "b.c"]},
             {"id": "C", "title": "C", "files": ["c.c"]}]

    def result(root):
        if (root / "rust-port/src/b.rs").exists():
            return ExecResult(101, "error[E0425]: bad\n --> src/b.rs:1:1\n")
        return ExecResult(0, "test result: ok. 1 passed; 0 failed;\n")

    report, ctx = await orchestrator.run_migration(
        MigrationRequest(repo_url=str(repo), ref=""), settings(tmp_path), scripted(steps), EventBus(),
        sandbox=CargoSandbox(result))

    def git(*args):
        return subprocess.run(["git", *args], cwd=ctx.root, capture_output=True, text=True, check=True).stdout

    assert ctx.flagged_steps == {"B", "C"}
    assert git("ls-tree", "-r", "--name-only", "HEAD", "rust-port/src").split() == [
        "rust-port/src/a.rs", "rust-port/src/lib.rs"]
    assert git("status", "--short") == ""
    lib = (ctx.root / "rust-port/src/lib.rs").read_text()
    assert "pub mod a;" in lib and "pub mod b;" not in lib and "pub mod c;" not in lib
    assert report.status == "success"


@pytest.mark.parametrize("output,status", [
    ("test result: ok. 0 passed; 0 failed;\n", "partial"),
    ("test result: ok. 1 passed; 0 failed;\n", "success"),
])
async def test_pr_only_for_verified_runs(tmp_path, monkeypatch, output, status):
    opened = []

    async def fake_pr(*args):
        opened.append(args)
        return "https://example.invalid/pr/1"

    monkeypatch.setattr(orchestrator.pull_request, "open_pull_request", fake_pr)
    repo = make_repo(tmp_path, {"a.c": "int a(void) { return 1; }\n"})
    report, _ = await orchestrator.run_migration(
        MigrationRequest(repo_url=str(repo), ref="", open_pr=True), settings(tmp_path, github_token="tok"),
        scripted([{"id": "A", "title": "A", "files": ["a.c"]}]), EventBus(),
        sandbox=CargoSandbox(lambda root: ExecResult(0, output)))
    assert report.status == status
    assert bool(opened) == (status == "success")


async def test_failed_push_never_exposes_the_token(tmp_path, monkeypatch):
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")  # no real network
    repo = make_repo(tmp_path, {"a.c": "int a(void) { return 1; }\n"})
    with pytest.raises(RuntimeError) as err:
        await pr.open_pull_request(repo, "https://github.com/o/n", "main", "b", "t", "b", "SECRETTOKEN")
    assert "SECRETTOKEN" not in str(err.value) and "127.0.0.1" in str(err.value)

    async def leaky(*args):
        raise RuntimeError("boom SECRETTOKEN")

    monkeypatch.setattr(orchestrator.pull_request, "open_pull_request", leaky)
    s, bus = settings(tmp_path, github_token="SECRETTOKEN"), EventBus()
    report, _ = await orchestrator.run_migration(
        MigrationRequest(repo_url=str(repo), ref="", open_pr=True), s,
        scripted([{"id": "A", "title": "A", "files": ["a.c"]}]), bus, sandbox=OkSandbox(), run_id="0" * 8)
    assert report.status == "success" and "could not open" in report.notes[0]
    assert "SECRETTOKEN" not in json.dumps([e.model_dump() for e in bus.history])
    assert load_report(s, "0" * 8)["status"] == "success"
    assert load_events(s, "0" * 8)[-1]["type"] == "run.finished"


def test_pr_repo_name_may_contain_dots():
    assert pr.parse_repo("https://github.com/o/lib.c") == ("o", "lib.c")
    assert pr.parse_repo("git@github.com:o/n.git") == ("o", "n")


@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() == 0, reason="needs /proc and a normal user")
def test_local_sandbox_hides_api_keys():
    code = (
        "import asyncio, pathlib; from polyglot.sandbox.base import LocalSandbox;"
        "print(asyncio.run(LocalSandbox().run(['sh', '-c', 'cat /proc/$PPID/environ; env'], pathlib.Path('.'))).output)"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT / "backend"), "NEBIUS_API_KEY": "PLANTED"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout
    assert "PLANTED" not in out and "PATH=" in out


async def test_missing_tool_is_reported_not_raised():
    assert (await LocalSandbox().run(["no-such-tool"], Path("."))).code == 127


async def test_missing_cargo_stops_before_spending_tokens(tmp_path):
    class NoCargo(OkSandbox):
        async def run(self, cmd, cwd, timeout=600):
            return ExecResult(127, "command not found: cargo")

    llm = scripted([])
    report, _ = await orchestrator.run_migration(
        MigrationRequest(repo_url=str(make_repo(tmp_path, {"a.c": "int a;\n"})), ref=""),
        settings(tmp_path), llm, EventBus(), sandbox=NoCargo())
    assert report.status == "failed" and "cargo is not available" in report.notes[0] and llm.calls == []


def test_symlinked_sources_are_ignored(tmp_path):
    (tmp_path / "secret").write_text("TOP")
    root = tmp_path / "r"
    root.mkdir()
    (root / "ok.c").write_text("int a;")
    (root / "evil.c").symlink_to(tmp_path / "secret")
    assert CppAdapter().source_files(root) == ["ok.c"]


def test_modules_do_not_collide_or_use_reserved_names():
    t = CppAdapter().assign_targets(["net/util.c", "net/util.h", "fs/util.c", "lib.c", "type.c", "main.c",
                                     "src/x.c", "include/x.h", "a-b.c", "a_b.c"])
    names = {k: Path(v).stem for k, v in t.items()}
    assert names["net/util.c"] == names["net/util.h"] == "net_util" and names["fs/util.c"] == "fs_util"
    assert (names["lib.c"], names["type.c"], names["main.c"]) == ("mod_lib", "mod_type", "mod_main")
    assert names["src/x.c"] == names["include/x.h"] == "x"
    assert names["a-b.c"] != names["a_b.c"]


def test_header_and_source_split_over_steps_are_rejoined():
    p = Plan(summary="", steps=[PlanStep(id="h", title="h", files=["a.h"]), PlanStep(id="c", title="c", files=["a.c"])])
    validate_and_repair(p, {"a.h", "a.c"}, [("a.c", "a.h")], {"a.h": "a.rs", "a.c": "a.rs"})
    assert [s.files for s in p.steps] == [["a.h", "a.c"]]


def test_valid_rust_is_accepted():
    code = "/// ```\n/// assert!(open('{'));\n/// ```\npub fn open<'a>(c: char) -> bool { c == '{' || \"}}\".is_empty() }\n"
    assert extract_code(f"Here you go:\n```rust\n{code}```\nDone.") == code
    r = RustAdapter()
    assert r.check_syntax(code, "x.rs") == []
    assert r.check_syntax("pub const MAX: i32 = 3;\n", "x.rs") == []
    assert r.check_syntax("pub fn a() { ", "x.rs") and r.check_syntax("// nothing", "x.rs")


def test_cargo_output_doc_test_failure_and_empty_suite():
    r = RustAdapter()
    s, failures = r.parse_test_output(
        "test result: ok. 3 passed; 0 failed;\ntest src/a.rs - add (line 2) ... FAILED\n"
        "test result: FAILED. 0 passed; 1 failed;\n", Path("."))
    assert not s.ok and (s.passed, s.failed) == (3, 1) and failures
    assert not r.parse_test_output("test result: ok. 0 passed; 0 failed;\n", Path("."))[0].ok


async def test_bundled_example_can_be_cloned(tmp_path):
    root = await clone_repo(str(ROOT / "examples" / "c-satadd"), "", tmp_path / "c")
    assert (root / "src" / "satadd.c").is_file() and (root / ".git").is_dir()


def test_only_files_with_errors_are_blamed(tmp_path):
    src = tmp_path / "rust-port/src"
    src.mkdir(parents=True)
    for n in ("good", "bad", "dep"):
        (src / f"{n}.rs").write_text("")
    out = ("warning: unused variable: `x`\n --> src/good.rs:1:9\n  |\n\n"
           "error[E0308]: mismatched types\n   --> src/bad.rs:3:5\nnote: function defined here\n   --> src/dep.rs:1:8\n\n"
           "warning: unused import\n --> src/good.rs:2:1\n\nerror: could not compile `x` due to 1 previous error\n")
    _, failures = RustAdapter().parse_test_output(out, tmp_path)
    assert [f.files for f in failures] == [["rust-port/src/bad.rs"]]
    out = ("warning: unused variable: `x`\n --> src/good.rs:1:9\n\ntest bad::tests::t ... FAILED\n\n"
           "---- bad::tests::t stdout ----\n\nthread 'x' panicked at src/dep.rs:4:5:\nboom\n\n"
           "test result: FAILED. 3 passed; 1 failed;\n")
    _, failures = RustAdapter().parse_test_output(out, tmp_path)
    assert [f.files for f in failures] == [["rust-port/src/bad.rs", "rust-port/src/dep.rs"]]


async def test_errors_uncovered_by_a_revert_are_reverted_too(tmp_path):
    repo = make_repo(tmp_path, {f"{n}.c": f"int {n}(void) {{ return 1; }}\n" for n in "abc"})

    def result(root):
        for n in "ab":
            if (root / f"rust-port/src/{n}.rs").exists():
                return ExecResult(101, f"warning: unused\n --> src/c.rs:1:1\nerror[E1]: bad\n --> src/{n}.rs:1:1\n")
        return ExecResult(0, "test result: ok. 1 passed; 0 failed;\n")

    report, ctx = await orchestrator.run_migration(
        MigrationRequest(repo_url=str(repo)), settings(tmp_path),
        scripted([{"id": n, "title": n, "files": [f"{n}.c"]} for n in "abc"]), EventBus(), sandbox=CargoSandbox(result))
    assert ctx.flagged_steps == {"a", "b"} and report.status == "success"


async def test_default_branch_is_used_whatever_its_name(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, {"a.c": "int a(void) { return 1; }\n"})
    subprocess.run(["git", "branch", "-M", "trunk"], cwd=repo, check=True)
    bases = []

    async def fake_pr(root, url, base, *args):
        bases.append(base)
        return "https://example.invalid/pr/1"

    monkeypatch.setattr(orchestrator.pull_request, "open_pull_request", fake_pr)
    report, _ = await orchestrator.run_migration(
        MigrationRequest(repo_url=f"file://{repo}", open_pr=True), settings(tmp_path, github_token="t"),
        scripted([{"id": "A", "title": "A", "files": ["a.c"]}]), EventBus(), sandbox=OkSandbox())
    assert report.status == "success" and bases == ["trunk"]
    with pytest.raises(ValueError, match="leave it empty"):
        await clone_repo(f"file://{repo}", "main", tmp_path / "c")


async def test_test_files_are_skipped_unless_asked_for(tmp_path):
    repo = make_repo(tmp_path, {
        "a.c": '#include "testhelp.h"\nint a(void) { return 1; }\n', "testhelp.h": "int h(void);\n",
        "latest.c": "int latest(void) { return 1; }\n", "tests/unity.c": "int u(void) { return 1; }\n",
        "a_test.c": "int t(void) { return 1; }\n"})
    for include, expected in ((False, {"a.c", "testhelp.h", "latest.c"}),
                              (True, {"a.c", "testhelp.h", "latest.c", "tests/unity.c", "a_test.c"})):
        _, ctx = await orchestrator.run_migration(
            MigrationRequest(repo_url=str(repo), include_tests=include), settings(tmp_path / str(include)),
            scripted([]), EventBus(), sandbox=OkSandbox())
        assert set(ctx.originals) == set(ctx.graph.files) == expected


def test_strings_comments_and_quotes_do_not_hide_functions():
    src = ('const char *u = "http://x"; /* it\'s "quoted */\nint real(void) { return 1; }\n'
           "char q = '\"';\nint after(void) { return '{'; }\n// don't\nint last(void) { return 2; }\n")
    assert [s.name for s in CppAdapter().index_source(src, "x.c").symbols] == ["real", "after", "last"]


def test_model_thinking_is_ignored():
    assert extract_code("<think>\n```rust\nfn draft() {}\n```\n</think>\n```rust\nfn done() {}\n```") == "fn done() {}\n"
    assert extract_json('<think>use {"a"}</think>Sure {ok}: ```json\n{"steps": [{"id": 1}]}\n```') == {"steps": [{"id": 1}]}


def test_functions_are_found_and_calls_are_not():
    src = """
#define MAX(a, b) \\
    helper(a, b)
API(char *) print(const char *s);
typedef int (*callback)(int);
extern "C" {
static inline int one(int a, int (*cb)(int)) { if (a) { return cb(a); } return other(a); }
}
namespace n { class K { public: int method() const; }; }
struct point *two(void) __attribute__((noreturn));
int table[] = { call(1), call(2) };
int x = call(3);
#ifdef A
int three(int a) {
#else
int three(long a) {
#endif
    return a;
}
int
four(int a)
{
    return strlen(a);
}
"""
    names = [s.name for s in CppAdapter().index_source(src, "x.cpp").symbols if s.kind == "function"]
    assert names == ["print", "one", "method", "two", "three", "four"]


def test_long_tables_are_indexed_quickly():
    table = "static const int t[] = {\n" + "  1, 2, 3, 4,\n" * 50_000 + "};\nint after(void) { return 1; }\n"
    began = time.perf_counter()
    assert [s.name for s in CppAdapter().index_source(table, "t.c").symbols] == ["after"]
    assert time.perf_counter() - began < 5  # used to take many minutes


def test_cpp_constructors_with_initialiser_lists():
    src = ("Foo::Foo(int a) : x(1), y{2}, z(3) {\n  call(a);\n}\nBar::Bar() noexcept : q(1) {}\n"
           "int after(void) { return 1; }\nclass K { MACRO(x) public: int method(int a); };\n")
    names = [s.name for s in CppAdapter().index_source(src, "x.cpp").symbols if s.kind == "function"]
    assert names == ["Foo", "Bar", "after", "method"]


def test_all_kinds_of_rust_functions_are_recognised():
    src = """pub const fn a() -> u8 { 1 }
pub unsafe extern "C" fn b(x: i32) {}
pub(crate) async fn c<T: Into<u8>>(t: T) {}
fn d<F: Fn(i32)>(f: F) {}
extern "C" fn e() {}
pub(crate) struct S;
pub union U { x: u8 }
"""
    symbols = {s.name: s.signature for s in RustAdapter().index_source(src, "x.rs").symbols}
    assert set(symbols) == {"a", "b", "c", "d", "e", "S", "U"} and symbols["b"] == "fn b(x: i32)"


def test_dependencies_follow_a_step_that_was_merged():
    step = lambda i, files, deps=(): PlanStep(id=i, title=i, files=files, depends_on=list(deps))
    p = Plan(summary="", steps=[step("h", ["a.h"]), step("c", ["a.c"]), step("z", ["z.c"], ["c"])])
    validate_and_repair(p, {"a.h", "a.c", "z.c"}, [], {"a.h": "a.rs", "a.c": "a.rs", "z.c": "z.rs"})
    assert {s.id: s.depends_on for s in p.steps} == {"h": [], "z": ["h"]}


async def test_failed_runs_report_what_they_used(tmp_path):
    llm = ScriptedLLM(lambda *a: "not json")
    report, _ = await orchestrator.run_migration(
        MigrationRequest(repo_url=str(make_repo(tmp_path, {"a.c": "int a;\n"}))), settings(tmp_path), llm, EventBus(),
        sandbox=OkSandbox())
    assert report.status == "failed" and report.llm_calls == llm.usage.calls == 2 and report.prompt_tokens == 20


async def test_branch_of_a_local_repo_and_base_of_a_tag(tmp_path, monkeypatch):
    repo = make_repo(tmp_path, {"a.c": "int a(void) { return 1; }\n"})
    for c in (["branch", "-M", "trunk"], ["tag", "v1"], ["checkout", "-qb", "feature"]):
        subprocess.run(["git", *c], cwd=repo, check=True)
    (repo / "b.c").write_text("int b;\n")
    for c in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "b"], ["checkout", "-q", "trunk"]):
        subprocess.run(["git", *c], cwd=repo, check=True)
    assert (await clone_repo(str(repo), "feature", tmp_path / "f") / "b.c").exists()

    bases = []

    async def fake_pr(root, url, base, *args):
        bases.append(base)
        return "https://example.invalid/pr/1"

    monkeypatch.setattr(orchestrator.pull_request, "open_pull_request", fake_pr)
    await orchestrator.run_migration(
        MigrationRequest(repo_url=f"file://{repo}", ref="v1", open_pr=True), settings(tmp_path, github_token="t"),
        scripted([{"id": "A", "title": "A", "files": ["a.c"]}]), EventBus(), sandbox=OkSandbox())
    assert bases == ["trunk"]


def test_macros_on_their_own_line_do_not_hide_the_next_function():
    src = 'TEST_FILE("a.c")\n\nvoid first(int c) { (void)c; }\nCASE((90)+9)\nint second(void)\n{\n}\nAPI(char *)\nthird(void);\n'
    symbols = {s.name: s.line for s in CppAdapter().index_source(src, "x.c").symbols if s.kind == "function"}
    assert symbols == {"first": 3, "second": 5, "third": 8}


def test_c_test_totals_are_counted():
    parse = lambda out: CppAdapter().parse_test_output(out, Path("."))
    jsmn = "./test/test_default\n\nPASSED: 16\nFAILED: 0\n./test/test_strict\n\nPASSED: 16\nFAILED: 0\n"
    summary, failures = parse(jsmn)
    assert (summary.passed, summary.failed, summary.ok, failures) == (32, 0, True, [])

    summary, _ = parse("PASS a\nPASS b\n2 passed, 0 failed\n")  # not counted twice
    assert (summary.passed, summary.failed, summary.ok) == (2, 0, True)

    summary, failures = parse("FAILED: nested arrays (at line 12)\nPASSED: 3\nFAILED: 1\n")
    assert (summary.passed, summary.failed, summary.ok) == (3, 1, False) and len(failures) == 1

    summary, failures = parse("PASSED: 3\nFAILED: 2\n")
    assert (summary.passed, summary.failed, summary.ok) == (3, 2, False) and failures


def test_repairs_see_the_c_code_of_that_module_only(tmp_path):
    files = {"a.c": "int a(void) { return 41; }\n", "a.h": "int a(void);\n", "b.c": "int b(void) { return 7; }\n"}
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    graph = build_graph(tmp_path, CppAdapter())
    ctx = RunContext(request=None, root=tmp_path, adapter=CppAdapter(), target_adapter=RustAdapter(), sandbox=None,
                     llm=None, bus=EventBus(), settings=None, graph=graph)
    shown = original_sources(ctx, graph.files["a.c"].target_path)
    assert files["a.c"] in shown and files["a.h"] in shown and "int b" not in shown
    assert original_sources(ctx, "rust-port/src/lib.rs") == ""


async def test_repair_prompt_contains_the_original(tmp_path):
    prompts = []

    class Llm:
        async def complete(self, tier, system, user):
            prompts.append(system + user)
            return "```rust\npub fn a() -> i32 { 41 }\n```"

    (tmp_path / "a.c").write_text("int a(void) { return 41; }\n")
    graph = build_graph(tmp_path, CppAdapter())
    rel = graph.files["a.c"].target_path
    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_text("pub fn a() -> i32 { 0 }\n")
    ctx = RunContext(request=MigrationRequest(repo_url="x"), root=tmp_path, adapter=CppAdapter(),
                     target_adapter=RustAdapter(), sandbox=None, llm=Llm(), bus=EventBus(), settings=None, graph=graph)
    assert await _repair_file(ctx, rel, [Failure(id="t")], Tier.BALANCED)
    assert "return 41" in prompts[0] and "only authority" in prompts[0]


def c_test_ctx(tmp_path, files, **kw):
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    ctx = RunContext(request=MigrationRequest(repo_url="x"), root=tmp_path, adapter=CppAdapter(),
                     target_adapter=RustAdapter(), sandbox=None, bus=EventBus(), settings=None,
                     graph=build_graph(tmp_path, CppAdapter(), include_tests=False), **{"llm": None, **kw})
    ctx.c_test_files = find_test_files(ctx)
    return ctx


C_FILES = {
    "a.c": "int add(int x, int y) { return x + y; }\nint main(void) { return 0; }\n",
    "b.c": "int mul(int x, int y) { return x * y; }\n",
    "test/test_a.c": "int test_add(void) { return add(1, 2) == 3; }\nint main(void) { return !test_add(); }\n",
}


def test_each_module_gets_the_c_tests_that_use_it(tmp_path):
    ctx = c_test_ctx(tmp_path, C_FILES)
    assert ctx.c_test_files == ["test/test_a.c"]
    assert "add(1, 2) == 3" in c_tests_for(ctx, ["a.c"])
    assert c_tests_for(ctx, ["b.c"]) == ""  # sharing only the name main is not a match

    (tmp_path / "test/test_a.c").write_text("int mul(int x, int y)\n{\n  return 0;\n}\nint t(void) { return add(1, mul(2, 3)); }\n")
    assert c_tests_for(ctx, ["a.c"]) and c_tests_for(ctx, ["b.c"]) == ""  # the test has its own mul


def test_long_c_tests_are_cut_between_functions(tmp_path):
    many = "".join(f"int test_{i}(void)\n{{\n  return add({i}, 1);\n}}\n" for i in range(2000))
    shown = c_tests_for(c_test_ctx(tmp_path, {**C_FILES, "test/test_a.c": many}), ["a.c"])
    assert MAX_CHARS * 0.9 < len(shown) < MAX_CHARS + 200 and shown.endswith("\n}\n```")


async def test_translation_is_retried_until_c_tests_are_ported(tmp_path):
    prompts = []
    own = "pub fn add(x: i32, y: i32) -> i32 { x + y }\n"
    ported = own + "#[cfg(test)]\nmod t {\n #[test]\n fn c_test_add() { assert_eq!(super::add(1, 2), 3); }\n}\n"

    class Llm:
        async def complete(self, tier, system, user):
            prompts.append(user)
            return f"```rust\n{own if len(prompts) == 1 else ported}```"

    ctx = c_test_ctx(tmp_path, {**C_FILES, "a.c": "int add(int x, int y) { return x + y; }\n"}, llm=Llm())
    step = PlanStep(id="1", title="a", files=["a.c"])
    result = await migrate_unit(ctx, step, ["a.c"], "rust-port/src/a.rs")
    assert result.ok and len(prompts) == 2
    assert "add(1, 2) == 3" in prompts[0] and "were not ported" in prompts[1]
    assert ported_tests((tmp_path / "rust-port/src/a.rs").read_text()) == {"c_test_add"}

    class Cheat:
        async def complete(self, *args):
            return f"```rust\n{own}```"

    ctx.llm = Cheat()  # a "repair" that just deletes the ported test
    assert not await _repair_file(ctx, "rust-port/src/a.rs", [Failure(id="t::c_test_add")], Tier.DEEP)
    assert "c_test_add" in (tmp_path / "rust-port/src/a.rs").read_text()


TWO_MODULES = {
    "base.h": "int add(int x, int y);\n",
    "base.c": '#include "base.h"\nint add(int x, int y) { return x + y; }\n',
    "app.c": '#include "base.h"\nint twice(int x) { return add(x, x); }\n',
}
BUILD_ERRORS = (
    "error[E0425]: cannot find value `first` in this scope\n --> src/base.rs:1:5\n\n"
    "warning: unused\n --> src/lib.rs:1:1\n\n"
    "error[E0308]: mismatched types\n --> src/app.rs:2:3\n" + "  | long note\n" * 600
)
TEST_ERRORS = (
    "test base::t::c_one ... FAILED\ntest base::t::c_two ... FAILED\ntest app::t::fine ... ok\n\nfailures:\n\n"
    "---- base::t::c_one stdout ----\nthread panicked at src/base.rs:9:5:\nfirst reason\n\n"
    "---- base::t::c_two stdout ----\nthread panicked at src/base.rs:12:5:\nsecond reason\n\n"
    "failures:\n    base::t::c_one\n    base::t::c_two\n\ntest result: FAILED. 1 passed; 2 failed; 0 ignored\n"
)


def test_each_file_gets_its_own_errors(tmp_path):
    (tmp_path / "rust-port/src").mkdir(parents=True)
    for name in ("base", "app", "lib"):
        (tmp_path / f"rust-port/src/{name}.rs").write_text("")
    _, failures = RustAdapter().parse_test_output(BUILD_ERRORS, tmp_path)
    assert [f.files for f in failures] == [["rust-port/src/base.rs"], ["rust-port/src/app.rs"]]
    assert "first" in failures[0].trace and "mismatched" not in failures[0].trace

    _, failures = RustAdapter().parse_test_output(TEST_ERRORS, tmp_path)
    assert "first reason" in failures[0].trace and "second reason" not in failures[0].trace
    assert "second reason" in failures[1].trace and "test result" not in failures[1].trace


class ScriptedCargo(OkSandbox):
    def __init__(self, outputs):
        self.outputs = outputs

    async def run(self, cmd, cwd, timeout=600):
        if cmd[:2] == ["cargo", "test"] and self.outputs:
            return ExecResult(101, self.outputs.pop(0))
        return await super().run(cmd, cwd, timeout)


async def run_two_modules(tmp_path, outputs):
    repairs = []

    def handler(tier, system, user):
        if "planning" in system:
            return json.dumps({"summary": "s", "steps": [
                {"id": "app", "title": "app", "files": ["app.c"], "depends_on": ["base"]},
                {"id": "base", "title": "base", "files": ["base.h", "base.c"]}]})
        n = len(repairs)
        if "You repair" in system:
            repairs.append(user)
            n += 1
        name = "base" if "rust-port/src/base.rs\n" in user.split("\nFile to repair: ")[-1].split("Write Rust module: ")[-1] else "app"
        fn = "add(x: i32, y: i32) -> i32 { x + y }" if name == "base" else "twice(x: i32) -> i32 { add(x, x) }"
        return f"```rust\npub fn {fn}\n// version {n}\n```"

    settings = Settings(_env_file=None, workdir=str(tmp_path / "work"), tavily_api_key="", nebius_api_key="test")
    report, ctx = await orchestrator.run_migration(
        MigrationRequest(repo_url=str(make_repo(tmp_path, TWO_MODULES))), settings, ScriptedLLM(handler), EventBus(),
        sandbox=ScriptedCargo(outputs))
    return report, ctx, repairs


async def test_compile_errors_do_not_use_up_the_rounds_for_failing_tests(tmp_path):
    report, _, repairs = await run_two_modules(tmp_path, [BUILD_ERRORS] * 4 + [TEST_ERRORS] * 2)
    assert report.status == "success", report.notes
    assert report.repair_iterations == 6
    # Dependencies are repaired first, and a dependent sees the result.
    base, app = repairs[:2]
    assert "File to repair: rust-port/src/base.rs" in base and "File to repair: rust-port/src/app.rs" in app
    assert "Modules it uses:" in app and "pub fn add(x: i32" in app and "// version 1\n" in app
    # All failing tests of a file are repaired together.
    assert "first reason" in repairs[-1] and "second reason" in repairs[-1]


async def test_repairs_end_and_the_rejected_code_is_kept(tmp_path):
    report, ctx, repairs = await run_two_modules(tmp_path, [TEST_ERRORS] * 5)
    assert report.repair_iterations == 4 and len(repairs) == 4
    assert report.status == "failed"
    assert not (ctx.root / "rust-port/src/base.rs").exists()
    assert set(ctx.rejected) == {"rust-port/src/base.rs", "rust-port/src/app.rs"}
    pairs = (await _collect_code(ctx))["pairs"]
    assert all(p["rust"] == "" and "pub fn" in p["rejected"] for p in pairs)


async def test_dependents_see_the_whole_interface_of_a_long_module(tmp_path):
    prompts = []

    class Llm:
        async def complete(self, tier, system, user):
            prompts.append(user)
            return "```rust\npub fn twice(x: i32) -> i32 { x * 2 }\n```"

    ctx = c_test_ctx(tmp_path, TWO_MODULES, llm=Llm())
    (tmp_path / "rust-port/src").mkdir(parents=True)
    (tmp_path / "rust-port/src/base.rs").write_text(
        "// filler\n" * 600 + "pub fn add_late() {}\n\n#[cfg(test)]\nmod tests { /* hidden */ }\n")
    await migrate_unit(ctx, PlanStep(id="1", title="app", files=["app.c"]), ["app.c"], "rust-port/src/app.rs")
    assert "pub fn add_late()" in prompts[0] and "hidden" not in prompts[0]
