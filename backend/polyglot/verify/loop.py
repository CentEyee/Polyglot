"""Phase 3: cargo test + self-correction.

Baseline C tests are recorded first. After translation we run the Rust crate.
Only NEW failures drive repairs. The balanced model handles the first round, the deep model the rest.
Errors that stop the crate from compiling and failing tests have separate limits: otherwise compile errors can use up
every round before a single test has run.
On exhaustion, implicated steps are reverted instead of shipping a red PR.
"""
from __future__ import annotations

from polyglot.adapters.rust import without_tests
from polyglot.analysis.c_tests import ported_tests, c_tests_for
from polyglot.context import RunContext
from polyglot.executor.codemods import ensure_rust_crate
from polyglot.executor.worker import MAX_CONTRACT
from polyglot.llm.client import Tier, extract_code
from polyglot.models import Failure, TestSummary
from polyglot.paths import read_inside, write_inside
from polyglot.planner.dag import waves
from polyglot.vcs import repo as git

REPAIR_SYSTEM = """You repair a Rust file after a C/C++ → Rust migration broke `cargo test` or the build.
Fix the root cause of every failure listed, in the file shown. Keep the migration intent (do not revert to C).
The original C/C++ is the only authority on behavior: the Rust must do what the C does, including its edge cases.
Tests named c_* were ported from the project's own C tests. When one fails, compare it with the C test shown: if it
says the same, the Rust code is wrong. The other tests were written by a model and can be wrong. If a test expects something the C does not do, correct that
expectation and leave the code faithful to the C. Never delete a test or loosen it just to make it pass.
Use the other modules of the crate exactly as they are shown; only this file can change. Other modules use its public
items too, so keep their names and signatures unless the failure is about them.
Prefer safe Rust. Return the COMPLETE updated file in one fenced rust block.
"""

MAX_FILES_PER_ITER = 3
MAX_TRACE = 16_000


async def run_tests(ctx: RunContext, *, rust: bool = False) -> tuple[TestSummary, list[Failure], str, int]:
    adapter = ctx.target_adapter if rust else ctx.adapter
    cmd = adapter.test_command()
    res = await ctx.sandbox.run(cmd, ctx.root, timeout=900)
    summary, failures = adapter.parse_test_output(res.output, ctx.root)
    if res.code != 0:
        summary.ok = False
        if not failures:
            failures = [Failure(id="<unparsed>", message="test command failed", trace=res.output[-4000:])]
    return summary, failures, res.output, res.code


def repair_targets(ctx: RunContext, failure: Failure) -> list[str]:
    src = [f for f in failure.files if f.endswith(".rs")]
    if src:
        return src
    # Map failing ids back to rust-port modules from the plan
    return list(dict.fromkeys(
        t for s in (ctx.plan.steps if ctx.plan else []) for t in s.target_files
    ))[:MAX_FILES_PER_ITER]


def _new_failures(ctx: RunContext, failures: list[Failure]) -> list[Failure]:
    # After language switch, every rust failure is "new"
    return failures


def original_sources(ctx: RunContext, rel: str) -> str:
    """The C/C++ a Rust module was translated from, so a repair cannot drift away from it."""
    files = [f for f in (ctx.graph.files if ctx.graph else {}) if ctx.target_path(f) == rel]
    blobs = [f"--- {f} ---\n```c\n{read_inside(ctx.root, f)}```" for f in files]
    if not blobs:
        return ""
    tests = c_tests_for(ctx, files)
    return ("Original C/C++ it was translated from:\n" + "\n\n".join(blobs) + "\n\n"
            + (f"The project's own C tests:\n{tests}\n\n" if tests else ""))


def used_modules(ctx: RunContext, rel: str) -> str:
    """The Rust modules this one builds on, as they are now."""
    files = [f for f in (ctx.graph.files if ctx.graph else {}) if ctx.target_path(f) == rel]
    shown = [f"// {t}\n{without_tests(text)[:MAX_CONTRACT]}"
             for t in ctx.dependency_modules(files) if (text := read_inside(ctx.root, t))]
    return "Modules it uses:\n```rust\n" + "\n\n".join(shown) + "\n```\n\n" if shown else ""


async def _repair_file(ctx: RunContext, rel: str, failures: list[Failure], tier: Tier) -> bool:
    source = read_inside(ctx.root, rel)
    if not source:
        return False
    prompt = (
        f"Migration: {ctx.request.instruction}\n"
        + "".join(f"Failing: {f.id}\n{f.message}\n\nTrace:\n{f.trace}\n\n" for f in failures)[:MAX_TRACE]
        + f"\n\n{original_sources(ctx, rel)}{used_modules(ctx, rel)}File to repair: {rel}\n```rust\n{source}```"
    )
    new = extract_code(await ctx.llm.complete(tier, REPAIR_SYSTEM, prompt))
    if ctx.target_adapter.check_syntax(new, rel) or new == source:
        return False
    if ported_tests(source) - ported_tests(new):  # dropping a real test is not a repair
        return False
    write_inside(ctx.root, rel, new)
    return True


def _by_file(ctx: RunContext, failures: list[Failure]) -> dict[str, list[Failure]]:
    """What to repair, with all failures of a file together. Dependencies first, so a dependent sees the repaired one."""
    out: dict[str, list[Failure]] = {}
    for failure in failures:
        for rel in repair_targets(ctx, failure)[:MAX_FILES_PER_ITER]:
            out.setdefault(rel, []).append(failure)
    order = [t for wave in (waves(ctx.plan) if ctx.plan else []) for s in wave for t in s.target_files]
    return dict(sorted(out.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else len(order)))


async def verify_and_repair(ctx: RunContext) -> tuple[TestSummary, int]:
    max_iters = ctx.request.max_repair_iters
    summary, failures, _, _ = await run_tests(ctx, rust=True)
    iters = 0
    rounds = {"build": 0, "tests": 0}
    while True:
        new = _new_failures(ctx, failures)
        ctx.bus.emit(
            "tests.run", iteration=iters, passed=summary.passed, failed=summary.failed,
            errors=summary.errors, new_failures=[f.id for f in new], rust=True,
        )
        if not new:
            return summary, iters
        kind = "tests" if summary.passed + summary.failed else "build"
        if rounds[kind] >= max_iters:
            break
        rounds[kind] += 1
        iters += 1
        tier = Tier.BALANCED if iters == 1 else Tier.DEEP
        touched: list[str] = []
        for rel, broken in _by_file(ctx, new).items():
            if len(touched) >= MAX_FILES_PER_ITER:
                break
            if await _repair_file(ctx, rel, broken, tier):
                touched.append(rel)
                ctx.bus.emit("repair.applied", iteration=iters, path=rel, tier=tier.value,
                             failure=", ".join(f.id for f in broken))
        if not touched:
            break
        await git.commit_paths(ctx.root, touched, f"repair: iteration {iters}")
        summary, failures, _, _ = await run_tests(ctx, rust=True)

    by_id = {s.id: s for s in ctx.plan.steps} if ctx.plan else {}
    # Removing one broken module can uncover errors rustc had not reached yet, so go again if needed.
    # Only modules the output points at are removed: a red crate is better than discarding good work.
    while failures:
        blamed = {f for failure in failures for f in failure.files}
        implicated = {sid for sid, step in by_id.items()
                      if sid not in ctx.flagged_steps and blamed & set(step.target_files)}
        if not implicated:
            break
        to_revert: set[str] = set()
        stack = list(implicated)
        while stack:
            sid = stack.pop()
            if sid in to_revert:
                continue
            to_revert.add(sid)
            stack += [s.id for s in by_id.values() if sid in s.depends_on]  # they need the module we remove
        for sid in sorted(to_revert - ctx.flagged_steps):
            for t in by_id[sid].target_files:
                if text := read_inside(ctx.root, t):
                    ctx.rejected[t] = text
            await git.restore_paths(ctx.root, by_id[sid].target_files, ctx.base_sha)
            ctx.flagged_steps.add(sid)
            reason = "tests still failing after repairs; reverted" if sid in implicated else "reverted: depends on a reverted step"
            ctx.bus.emit("step.flagged", step=sid, reason=[reason])
        paths = [f for sid in to_revert for f in by_id[sid].target_files]
        left = {t for s in by_id.values() for t in s.target_files if (ctx.root / t).is_file()}
        paths += ensure_rust_crate(ctx.root, left)
        await git.commit_paths(ctx.root, paths, "revert: steps that could not be verified")
        summary, failures, _, _ = await run_tests(ctx, rust=True)
        ctx.bus.emit(
            "tests.run", iteration=iters, passed=summary.passed, failed=summary.failed,
            errors=summary.errors, new_failures=[f.id for f in failures], rust=True,
        )
    return summary, iters
