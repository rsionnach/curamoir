"""R5-R1 and R5-R33: round 0, the gate's deterministic pre-pass.

Before any model is dispatched, round 0 runs on ``BASE..HEAD`` what needs
none: the caller's steps (``curamoir-lint``, the configured linters and type
check, the full suite) and the provenance mechanical checks of R5-R33. Any
failure ends the gate ``PREFLIGHT_FAILED``, with the tool output as the
record (§11: a ``preflight`` round's ``preflight.steps``).

**The R5-R33 checks**, over the test files the change adds or touches:

- the bundled test guard rules (``examples/python/``, principle
  ``tests-actually-run``: a module-level skip, a layout-relative path, an
  early return in a test body, an except that swallows, a collection-time
  parametrise list with no minimum), run in process by ``curamoir-lint``'s
  own runner, whatever rules the repository installs;
- from the suite's own per-test results (JUnit XML, each case attributed
  to a test file by its class name): no test the change added or changed
  was skipped or left out of the run (deselected, or never collected), and
  no changed test module collected nothing.

A hit is a blocking finding under the provenance lens, recorded in the round
with ``model`` None; a check that cannot run blocks as well, so round 0
never passes having looked at less than it says.

**An accepted skip** (R5-R33 as amended 2026-11-30, cm-8ap.29). The caller
may name skip reasons it has accepted (``gate.round0.accepted_skips``): a
changed test, or a changed module skipped as a whole, whose JUnit skip
message equals one of them exactly is recorded as a MINOR provenance
finding saying so, never dropped; any other skip stays CRITICAL. Exact text
only, no prefix, pattern or glob, so an acceptance cannot grow to cover a
skip nobody read. The round passes when no step failed, every check ran and
no finding is CRITICAL or IMPORTANT.

**What the caller supplies** (Rob, 2026-11-18). The steps and the function
that runs them. Round 0 has no default run function and reads no
configuration: where a step runs and under what isolation (R5-R44's OS
sandbox, or a hosted runner's VM) is the gate job's, as are the config keys
that name the steps. A run function takes a :class:`Step` and the checkout
and returns a :class:`StepRun`; for the suite step (``suite=True``) it also
returns the JUnit XML of that run, produced with
``--junitxml=<file> --rootdir=<checkout>``: pytest names each case's class
from its rootdir, not its working directory, so ``--rootdir`` is what makes
those names the checkout's modules. A case is attributed to a changed test
file by that class name alone (``_attribute``); results named for no test
file in the checkout are refused as unreadable, never read as "collected
nothing", and a case two files fit equally makes them "cannot attribute". Round 0 itself runs no
repository code: the guard rules are read by ast-grep, and the test files by
``ast``.

Round 1 (R5-R2, R5-R3, R5-R9, E5-R24) is at the end of this module: the
lens prompts, the budget pre-check and each lens's hard cap made before any
dispatch (plan_caps), the four reviewers run at once, and their findings
merged deterministically. The fix
rounds and the loop are the gate job's.
"""

from __future__ import annotations

import ast
import contextlib
import datetime
import math
import os
import re
import signal
import stat
import threading
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from pathlib import Path

from curamoir import fix_step, plugin_files
from curamoir.gate import findings, record
from curamoir.gate.findings import fingerprint
from curamoir.git_guard import GitGuardError, git, tree_changes, verify_git_state
from curamoir.lint import DEFAULT_TIMEOUT, LintError, run_rules
from curamoir.principles import PrincipleError, parse_principles
from curamoir.rules import ALWAYS_EXCLUDED, ROOT_EXCLUDED, RuleError, parse_rule

#: The principle the R5-R33 guard rules cite (templates/principles.md).
GUARD_PRINCIPLE = "tests-actually-run"

#: A test file, as the guard rules scope it (`files:` in each rule) and as
#: pytest collects one by default.
TEST_FILE = re.compile(r"(?:.*/)?(?:test_[^/]*|[^/]*_test)\.py")

#: pytest's default prefixes for a test function and a test class.
TEST_FUNCTION_PREFIX = "test"
TEST_CLASS_PREFIX = "Test"

#: The most JUnit XML round 0 reads. A suite's results are kilobytes to a
#: few megabytes; anything past this is refused, not parsed.
MAX_JUNIT_BYTES = 64 << 20

LENS = "provenance"

_HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


class Round0Error(ValueError):
    """Round 0 was called wrongly: the checkout is not ``head`` as
    committed, or the steps are not a valid set. Nothing was run."""


@dataclass(frozen=True)
class Step:
    """One deterministic step: a name for the record, the argv to run, and
    a bound in seconds that the run function enforces. ``suite`` marks the
    full suite, whose run also returns its JUnit XML."""

    name: str
    argv: tuple
    timeout: float
    suite: bool = False


@dataclass(frozen=True)
class StepRun:
    """What a run function returns for one step: its exit status (None if
    it was killed or never started, with the reason in ``output``), its
    combined stdout and stderr, how long it took, and for the suite step its
    JUnit XML (None when there is none)."""

    exit: int | None
    output: bytes
    duration_s: float
    junit_xml: bytes | None = None


RunFunction = Callable[[Step, Path], StepRun]


@dataclass(frozen=True)
class Round0:
    """Round 0's outcome: the record round (``kind: preflight``), ready for
    :func:`record.append_round`, and whether it passed."""

    round: dict
    passed: bool
    findings: tuple = field(default=())
    failed_steps: tuple = field(default=())


def run_round0(repo, *, base: str, head: str, steps: Sequence[Step], run: RunFunction,
               test_paths: Sequence[str], test_excludes: Sequence[str] = (),
               ast_grep: str | None,
               ast_grep_timeout: float = DEFAULT_TIMEOUT, n: int = 1,
               accepted_skips: Sequence[str] = ()) -> Round0:
    """Run round 0 on ``base..head`` in ``repo``, a checkout of ``head``
    with no tracked change.

    The R5-R33 checks read the changed test files first, before any step
    runs repository code that could rewrite them; then every step runs, in
    order, whatever the ones before it did, so the record holds all of their
    output; then the checkout is checked again, and a step that moved HEAD
    or changed a tracked file fails the round. ``test_paths`` are the
    repo-relative directories (or files) the suite collects tests from, the
    project's ``testpaths`` (``"."`` for the whole repository): a changed
    ``test_*.py`` outside them (a fixture named like a test) is not one of
    the suite's tests and is not checked, and neither is one under
    ``test_excludes`` (what the project's ``collect_ignore`` or
    ``norecursedirs`` keeps out).
    ``ast_grep`` is the ast-grep binary the guard rules need (None: they
    cannot run, which fails the round). ``n`` is the round's number in the
    record. ``accepted_skips`` are skip messages the caller has accepted
    (module docstring, "An accepted skip"): a changed test skipped for one of
    them exactly is a MINOR finding, not a CRITICAL one. The round passes
    when every step exited 0, every check ran and no finding is CRITICAL or
    IMPORTANT."""
    repo = Path(repo).resolve()
    _check_steps(steps)
    scope = _check_test_paths(test_paths, "test_paths")
    excluded = _check_test_excludes(test_excludes, scope)
    if isinstance(accepted_skips, str) or not all(
            isinstance(reason, str) and reason for reason in accepted_skips):
        raise Round0Error("accepted_skips is a sequence of non-empty skip messages")
    _check_checkout(repo, base, head)
    started = _now()

    changed = [path for path in _changed_test_files(repo, base, head)
               if _under(path, scope) and not _under(path, excluded)]
    findings, available = _guard_findings(repo, changed, ast_grep, ast_grep_timeout)
    read = _read_tests(repo, base, head, changed)
    every_test_file = _test_files_at(repo, head)

    step_records, failed, junit = [], [], None
    for step in steps:
        outcome = run(step, repo)
        if not isinstance(outcome, StepRun):
            raise Round0Error(f"the run function returned {type(outcome).__name__} for "
                              f"{step.name!r}, not a StepRun")
        step_records.append(_step_record(step, outcome))
        if outcome.exit != 0:
            failed.append(step.name)
        if step.suite:
            junit = outcome.junit_xml

    moved, where = _moved_by_the_steps(repo, head)
    if moved:
        findings.append(_run_finding(where, 1, 1, "a step changed the checkout round 0 ran "
                                     "on, so its results are not head's", moved))
    findings += _run_findings(changed, read, every_test_file, junit, frozenset(accepted_skips))
    for finding in findings:
        finding["fingerprint"] = fingerprint(LENS, finding["path"], finding["claim"])
        finding["status"] = "open"

    round_ = {
        "n": n, "kind": "preflight", "head": head, "started": started, "ended": _now(),
        "lenses": {LENS: {"model": None, "status": "ok" if available else "UNAVAILABLE",
                          "findings": findings}},
        "preflight": {"steps": step_records},
    }
    blocking = [f for f in findings if f["severity"] in ("CRITICAL", "IMPORTANT")]
    return Round0(round=round_, passed=not failed and not blocking and available,
                  findings=tuple(findings), failed_steps=tuple(failed))


def write_round0(repo, bead: str, result: Round0) -> dict:
    """Append round 0 to the bead's record (started by the caller with
    :func:`record.start`) and, when it failed, end the gate there: the
    verdict ``PREFLIGHT_FAILED``, keyed to the tree round 0 ran on."""
    written = record.append_round(repo, bead, result.round)
    if result.passed:
        return written
    head = result.round["head"]
    try:
        tree = git(repo, "rev-parse", f"{head}^{{tree}}").decode("ascii").strip()
    except GitGuardError as error:
        raise record.RecordError(f"the tree of {head} cannot be read: {error}") from error
    return record.set_verdict(repo, bead, "PREFLIGHT_FAILED", tree_sha=tree, head_sha=head,
                              at=result.round["ended"])


def guard_rules():
    """(rules, principles): the bundled test guard rules, every rule in
    plugin_files.PYTHON_EXAMPLES citing GUARD_PRINCIPLE, and the starter
    principles they resolve in. RuleError if there are none or one does
    not load: round 0 never runs fewer checks than it ships."""
    try:
        principles = parse_principles(
            (plugin_files.TEMPLATES / "principles.md").read_text(encoding="utf-8"))
    except (OSError, PrincipleError) as error:
        raise RuleError(f"the starter principles cannot be read: {error}") from error
    known = {p.id for p in principles.principles}
    rules = []
    for path in sorted(plugin_files.PYTHON_EXAMPLES.glob("*.yaml")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            raise RuleError(f"{path.name}: cannot be read: {error}") from error
        rule = parse_rule(text, source=path.name, known_principles=known)
        if rule.principle == GUARD_PRINCIPLE:
            rules.append(rule)
    if not rules:
        raise RuleError(f"no rule in {plugin_files.PYTHON_EXAMPLES} cites {GUARD_PRINCIPLE}")
    return rules, principles


# --- the checkout and the steps --------------------------------------------

def _check_steps(steps) -> None:
    if not isinstance(steps, Sequence) or not steps:
        raise Round0Error("round 0 needs its steps, the full suite among them")
    names = set()
    for step in steps:
        if not isinstance(step, Step):
            raise Round0Error(f"a step is a gate.rounds.Step, not {type(step).__name__}")
        if not (isinstance(step.name, str) and step.name.strip()) or step.name in names:
            raise Round0Error(f"step names are distinct non-empty text: {step.name!r}")
        names.add(step.name)
        if not (isinstance(step.argv, tuple) and step.argv
                and all(isinstance(a, str) for a in step.argv)):
            raise Round0Error(f"step {step.name!r}: argv is a non-empty tuple of strings")
        if type(step.timeout) not in (int, float) or not step.timeout > 0:
            raise Round0Error(f"step {step.name!r}: timeout is a positive number of seconds")
    suites = [step.name for step in steps if step.suite]
    if len(suites) != 1:
        raise Round0Error(f"exactly one step is the full suite (suite=True), not {len(suites)}: "
                          "the R5-R33 run checks read its results")


def _check_test_paths(paths, name, empty=False) -> tuple:
    """``paths`` as normalised repo-relative paths, "" for ``"."`` (the
    whole repository)."""
    if isinstance(paths, str) or not isinstance(paths, Sequence) or (not paths and not empty):
        raise Round0Error(f"{name} is a {'' if empty else 'non-empty '}sequence of repo-relative "
                          "paths (directories or files)")
    scope = []
    for root in paths:
        if root == ".":
            scope.append("")
            continue
        parts = root.strip("/").split("/") if isinstance(root, str) else []
        if not parts or root.startswith("/") or any(p in ("", ".", "..") for p in parts):
            raise Round0Error(f"test path {root!r} in {name} is not a plain repo-relative path")
        scope.append("/".join(parts))
    return tuple(scope)


def _check_test_excludes(excludes, scope: tuple) -> tuple:
    """``excludes`` as normalised paths, refusing what would blind round 0
    (cm-awk items 1 and 2).

    A glob is refused rather than matched: ``_under`` compares whole path
    prefixes, so ``**/fixtures`` would match nothing and the files it was
    meant to keep out would be checked, or (worse for the reader) look
    excluded. An exclude equal to, or a parent of, a ``test_paths`` root
    (``"."`` is the parent of every one) removes every changed test from the
    R5-R33 checks while the round passes."""
    if isinstance(excludes, Sequence) and not isinstance(excludes, str):
        for entry in excludes:
            if isinstance(entry, str) and any(c in entry for c in "*?["):
                raise Round0Error(f"test_excludes entry {entry!r} has a glob character: globs are "
                                  "not matched, so name each directory or file")
    excluded = _check_test_paths(excludes, "test_excludes", empty=True)
    for entry, exclude in zip(excludes, excluded, strict=True):
        for root in scope:
            if exclude == "" or root == exclude or root.startswith(exclude + "/"):
                raise Round0Error(f"test_excludes entry {entry!r} covers the whole of test path "
                                  f"{root or '.'!r}, which would turn off every R5-R33 check")
    return excluded


def _under(path: str, roots: tuple) -> bool:
    return any(root == "" or path == root or path.startswith(root + "/") for root in roots)


def _moved_by_the_steps(repo: Path, head: str) -> tuple:
    """(why, path): why the checkout is no longer ``head`` as committed
    after the steps, and the first file changed ("." when HEAD moved or the
    checkout cannot be read); ("", "") when it still is head."""
    try:
        checked_out = git(repo, "rev-parse", "HEAD").decode("ascii").strip()
        dirty = git(repo, "status", "--porcelain", "-z", "--untracked-files=no",
                    "--ignore-submodules=all")
    except GitGuardError as error:
        return f"the checkout cannot be read after the steps: {error}", "."
    if checked_out != head:
        return f"HEAD is {checked_out} after the steps, not {head}", "."
    if dirty:
        names = [entry[3:].decode("utf-8", "replace") for entry in dirty.split(b"\0")
                 if len(entry) > 3]
        return "tracked files changed by the steps: " + ", ".join(names[:10]), names[0]
    return "", ""


def _check_checkout(repo: Path, base: str, head: str) -> None:
    """``repo`` is ``head`` checked out with no tracked change, and both
    ends are commits: round 0 reads the files on disk as ``head``'s."""
    try:
        for name, value in (("base", base), ("head", head)):
            if not (isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value)):
                raise Round0Error(f"{name} must be a full commit id")
            git(repo, "cat-file", "-e", f"{value}^{{commit}}")
        checked_out = git(repo, "rev-parse", "HEAD").decode("ascii").strip()
        dirty = git(repo, "status", "--porcelain", "-z", "--untracked-files=no",
                    "--ignore-submodules=all")
    except GitGuardError as error:
        raise Round0Error(f"{repo} cannot be read as a checkout of {head}: {error}") from error
    if checked_out != head:
        raise Round0Error(f"{repo} has {checked_out} checked out, not head {head}")
    if dirty:
        raise Round0Error(f"{repo} has tracked changes, so its files are not head's")


def _step_record(step: Step, outcome: StepRun) -> dict:
    duration = outcome.duration_s
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
        raise Round0Error(f"the run function gave step {step.name!r} a duration_s of "
                          f"{duration!r}, not a finite number of seconds")
    output = outcome.output if isinstance(outcome.output, bytes) else b""
    text = output.decode("utf-8", "replace")
    return {"name": step.name, "argv": list(step.argv),
            "exit": outcome.exit if type(outcome.exit) is int else None,
            "duration_s": round(float(outcome.duration_s), 3),
            "output_tail": text[-record.PREFLIGHT_TAIL_CHARS:],
            "output_bytes": len(output)}


# --- R5-R33: which tests the change touched ---------------------------------

def _changed_test_files(repo: Path, base: str, head: str) -> list:
    """The test files ``base..head`` adds, modifies, renames into or copies,
    as repo-relative POSIX paths; a deleted one has nothing left to run."""
    out = git(repo, "diff", "--name-only", "-z", "-M", "--diff-filter=AMRC", base, head)
    paths = [p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p]
    return sorted(p for p in paths if TEST_FILE.fullmatch(p))


def _changed_lines(repo: Path, base: str, head: str, path: str) -> set:
    """The lines of ``path`` at ``head`` that ``base..head`` adds or changes,
    and for a deletion the line it was deleted after (and the one after
    that), so a test that only lost lines still counts as changed."""
    out = git(repo, "diff", "-U0", "--no-color", "--no-ext-diff", base, head, "--", path)
    lines = set()
    for start, count in _HUNK.findall(out):
        first, length = int(start), 1 if count == b"" else int(count)
        lines.update(range(first, first + length) if length else (first, first + 1))
    return lines


def _tests_in(source: str):
    """[(class chain, function name, first line, last line, collected by
    name, xfails first)] for every function named ``test*`` defined in the
    module or in its classes, under any block (``if``, ``try``, ``for``,
    ``with``, ``match`` ...), but not inside another function. The first
    line is the first decorator's.

    "Collected by name" is whether pytest's default rules collect it on its
    name alone: at module level, or in classes each named ``Test*`` or with a
    direct ``*TestCase`` base. Only such a test is reported as left out of
    the run when the run does not name it; any other (a test in a subclass
    of a project base class, a mixin's method) is checked only through what
    the run reports for it. "Xfails first" marks a test whose first
    statement is ``pytest.xfail(...)``: its expected failure means none of
    it ran."""
    tree = ast.parse(source)
    found = []

    def visit(body, chain, by_name):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith(TEST_FUNCTION_PREFIX):
                    first = min([node.lineno] + [d.lineno for d in node.decorator_list])
                    found.append((chain, node.name, first, node.end_lineno, by_name,
                                  _xfails_first(node)))
            elif isinstance(node, ast.ClassDef):
                visit(node.body, (*chain, node.name),
                      by_name and (node.name.startswith(TEST_CLASS_PREFIX)
                                   or any(map(_is_test_case, node.bases))))
            else:
                for block in _blocks(node):
                    visit(block, chain, by_name)

    visit(tree.body, (), True)
    return found


def _blocks(node):
    """The statement lists directly inside a compound statement, whatever
    its kind: bodies, else branches, finally, except handlers and match
    cases."""
    for name in ("body", "orelse", "finalbody"):
        value = getattr(node, name, None)
        if isinstance(value, list):
            yield value
    for name in ("handlers", "cases"):
        for part in getattr(node, name, None) or ():
            yield part.body


def _xfails_first(function) -> bool:
    first = function.body[0] if function.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
            and len(function.body) > 1:
        first = function.body[1]
    call = first.value if isinstance(first, ast.Expr) else None
    return isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) \
        and call.func.attr == "xfail" and getattr(call.func.value, "id", "") == "pytest"


def _is_test_case(base) -> bool:
    """Whether a class base names a ``unittest.TestCase`` (or a subclass
    named for it): pytest collects such a class whatever its own name."""
    name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
    return name.endswith("TestCase")


def _read_tests(repo: Path, base: str, head: str, changed: list) -> dict:
    """{path: (tests, changed lines)} for each changed test file, read
    before any step runs, or {path: finding} for one that cannot be read or
    parsed."""
    read = {}
    for path in changed:
        try:
            source = (repo / path).read_text(encoding="utf-8", errors="replace")
            tests = _tests_in(source)
        except OSError as error:
            read[path] = _run_finding(path, 1, 1, f"{path} cannot be read, so its tests "
                                      "cannot be told apart", str(error))
            continue
        except SyntaxError as error:
            read[path] = _run_finding(path, error.lineno or 1, error.lineno or 1,
                                      f"{path} does not parse, so its tests cannot run",
                                      str(error))
            continue
        read[path] = (tests, _changed_lines(repo, base, head, path))
    return read


# --- R5-R33: the guard rules -------------------------------------------------

def _guard_findings(repo: Path, changed: list, ast_grep, timeout):
    """(findings, available): a finding per guard-rule hit in ``changed``,
    and whether every guard rule ran. A rule that could not run is one
    finding saying so, and ``available`` is False."""
    # The lint walk never searches these directories (rules.ALWAYS_EXCLUDED
    # anywhere, rules.ROOT_EXCLUDED at the root), so no rule can check a
    # test file in one; the run checks below still see it.
    searchable = [path for path in changed if not _lint_excluded(path)]
    if not searchable:
        return [], True
    try:
        rules, principles = guard_rules()
        result = run_rules(repo, rules, principles, searchable, ast_grep=ast_grep,
                           ast_grep_timeout=timeout)
    except (RuleError, LintError) as error:
        return [_unavailable(searchable[0], str(error))], False
    findings, seen = [], {}
    for v in result.violations:
        # The message quotes only the match, so two identical hits in one
        # file would share a claim, and so a fingerprint; the count keeps
        # each one its own finding.
        key = (v.path, v.rule_id, v.message)
        seen[key] = seen.get(key, 0) + 1
        again = f" (occurrence {seen[key]} in this file)" if seen[key] > 1 else ""
        findings.append({
            "lens": LENS, "severity": "IMPORTANT", "path": v.path,
            "start_line": v.line, "end_line": v.end_line,
            "claim": f"{v.rule_id}: {v.message}{again}",
            "evidence": v.match, "fix": v.fix, "verification_level": "script",
            "resolves": None, "regression": False,
        })
    if result.skipped:
        findings.append(_unavailable(searchable[0], "; ".join(
            f"rule {skipped.rule_id}: {skipped.reason}" for skipped in result.skipped)))
    return findings, not result.skipped


def _lint_excluded(path: str) -> bool:
    parts = path.split("/")
    return parts[0] in ROOT_EXCLUDED or any(part in ALWAYS_EXCLUDED for part in parts[:-1])


def _unavailable(path: str, reason: str) -> dict:
    return {"lens": LENS, "severity": "CRITICAL", "path": path, "start_line": 1,
            "end_line": 1,
            "claim": "the R5-R33 guard checks could not run over the changed test files, "
                     "so round 0 has not shown them free of the shapes that make a test "
                     "pass without checking anything",
            "evidence": reason, "fix": None, "verification_level": "script",
            "resolves": None, "regression": False}


# --- R5-R33: what the suite run shows ----------------------------------------

def _test_files_at(repo: Path, head: str) -> list:
    """Every test file in ``head``'s tree, the candidates a JUnit case's
    class name is attributed among."""
    out = git(repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", head)
    paths = [p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p]
    return sorted(p for p in paths if TEST_FILE.fullmatch(p))


def _attribute(cases: list, test_files: list):
    """({path: [case, ...]}, {path: [case, ...]}): each case attributed to
    the test file whose dotted module name its class name is, or begins
    (followed by a dot), the longest such name winning; and the cases that
    fit two or more files equally, under each of those files.

    By class name only (Rob, 2026-11-23): pytest names a case for the module
    that collects it, while xunit1's ``file`` names the file that defines
    the test function (an inherited, imported or star-imported test names
    its base module's file), and other JUnit families have no ``file``. The
    longest match keeps a sibling package's cases (tests.test_a.test_inner,
    under tests/test_a/) and a dotted directory's (tests.v1.2.test_x, under
    tests/v1.2/) from being taken for tests/test_a.py or tests/v1.py. A
    module-level entry (pytest's report on collecting the module itself) has
    no class name and is named for the module, so it is attributed by name."""
    dotted = {path: path[:-len(".py")].replace("/", ".") for path in test_files}
    owned, tied = {}, {}
    for case in cases:
        key = case["classname"] or case["name"]
        fits = [path for path, name in dotted.items()
                if key == name or key.startswith(name + ".")]
        if not fits:
            continue
        longest = max(len(dotted[path]) for path in fits)
        best = [path for path in fits if len(dotted[path]) == longest]
        for path in best:
            (owned if len(best) == 1 else tied).setdefault(path, []).append(case)
    return owned, tied


def _run_findings(changed: list, read: dict, test_files: list, junit,
                  accepted: frozenset = frozenset()) -> list:
    """A finding for each changed test module that collected nothing or
    whose results cannot be attributed to it alone, each changed test that
    was skipped or not run, and a suite whose results cannot be read.
    Nothing to check when no test file changed."""
    if not changed:
        return []
    cases = _junit_cases(junit)
    if isinstance(cases, str):
        return [_run_finding(changed[0], 1, 1, f"the full suite's per-test results cannot be "
                             f"read ({cases}), so round 0 cannot show that the changed tests "
                             "ran", "the suite step's JUnit XML")]
    owned, tied = _attribute(cases, test_files)
    if not owned and not tied:
        named = sorted({c["classname"] or c["name"] for c in cases})
        return [_run_finding(changed[0], 1, 1, "the full suite's per-test results cannot be "
                             "read (no test case is named for a test file in the checkout, as "
                             "when pytest's rootdir is not the checkout's root), so round 0 "
                             "cannot show that the changed tests ran",
                             "class names: " + ", ".join(named[:5]))]
    findings = []
    for path in changed:
        module = path[:-len(".py")].replace("/", ".")
        if isinstance(read[path], dict):
            findings.append(read[path])
            continue
        tests, touched = read[path]
        if path in tied:
            findings.append(_run_finding(
                path, 1, 1, f"the full suite's results cannot be attributed to {path} alone "
                "(a test case's name fits it and another test file equally), so round 0 "
                "cannot show whether its tests ran",
                "; ".join(f"{c['classname'] or c['name']}::{c['name']}"
                          for c in tied[path][:5])))
            continue
        in_module = owned.get(path, [])
        # A module-level entry (named for the module, no class) is pytest's
        # report on collecting the module itself: an error, or a skip of the
        # whole module. Only the other entries are tests.
        whole = [c for c in in_module if c["name"] == module and not c["classname"]]
        if not [c for c in in_module if c not in whole]:
            skipped = [c for c in whole if c["kind"] == "skipped"]
            if skipped and all(c["reason"] in accepted for c in skipped):
                findings.append(_accepted_skip(path, 1, 1, path, skipped[0]["reason"]))
            elif skipped:
                findings.append(_run_finding(
                    path, 1, 1, f"{path} was skipped as a whole in the full suite's run, so "
                    "none of its tests ran", skipped[0]["message"] or "collection skipped"))
            else:
                findings.append(_run_finding(
                    path, 1, 1, f"{path} collected no test in the full suite's run, so "
                    "nothing in it ran", f"no test case under {module} in the JUnit XML"
                    + (f"; collection error: {whole[0]['message']}" if whole else "")))
            continue
        for chain, name, first, last, by_name, xfails_first in tests:
            if not touched.intersection(range(first, last + 1)):
                continue
            classname = ".".join((module, *chain))
            runs = [c for c in in_module
                    if c["classname"] == classname and c["name"].split("[", 1)[0] == name]
            node = "::".join((path, *chain, name))
            if not runs:
                if not by_name:
                    continue
                findings.append(_run_finding(
                    path, first, last, f"{node} was not in the full suite's run (deselected "
                    "or never collected), so the change to it was not tested",
                    f"no test case {classname}.{name} in the JUnit XML"))
                continue
            skipped = [c for c in runs if c["kind"] == "skipped"
                       or (xfails_first and c["kind"] == "xfailed")]
            if skipped and all(c["kind"] == "skipped" and c["reason"] in accepted
                               for c in skipped):
                findings.append(_accepted_skip(path, first, last, node, skipped[0]["reason"]))
            elif skipped:
                findings.append(_run_finding(
                    path, first, last, f"{node} was skipped in the full suite's run, so the "
                    "change to it was not tested",
                    "; ".join(f"{c['name']}: {c['message']}" for c in skipped[:5])))
    return findings


def _accepted_skip(path, first, last, node, reason) -> dict:
    """A changed test skipped for a reason the caller accepted (module
    docstring, "An accepted skip"): recorded, never dropped, and MINOR."""
    return {**_run_finding(path, first, last, f"{node} was skipped for an accepted reason: "
                           f"{reason}", reason), "severity": "MINOR"}


def _run_finding(path, first, last, claim, evidence) -> dict:
    return {"lens": LENS, "severity": "CRITICAL", "path": path, "start_line": first,
            "end_line": last, "claim": claim, "evidence": evidence or "(none)",
            "fix": None, "verification_level": "reproduced", "resolves": None,
            "regression": False}


def _junit_cases(junit):
    """Every ``testcase`` in ``junit`` as {file, classname, name, kind,
    message, reason}, ``reason`` the reason a skip gave (_skip_reason; what
    an accepted skip is matched against, while ``message`` adds the skip's
    text),
    ``kind`` one of passed, failed, error, skipped, xfailed (an
    expected failure that ran; one marked ``run=False``, reported
    ``[NOTRUN]``, never ran and is ``skipped``); or a string saying why
    there are none to read."""
    if junit is None:
        return "the suite step returned no JUnit XML"
    if not isinstance(junit, bytes):
        return f"the JUnit XML is {type(junit).__name__}, not bytes"
    if len(junit) > MAX_JUNIT_BYTES:
        return f"the JUnit XML is {len(junit)} bytes, over {MAX_JUNIT_BYTES}"
    if b"<!DOCTYPE" in junit or b"<!ENTITY" in junit:
        return "the JUnit XML declares a DOCTYPE or an entity, which pytest never writes"
    try:
        root = ElementTree.fromstring(junit)
    except ElementTree.ParseError as error:
        return f"the JUnit XML does not parse: {error}"
    cases = []
    for case in root.iter("testcase"):
        kind, message, reason = "passed", "", ""
        for child in case:
            # An xfail ran and failed as expected, so it counts as run;
            # one with run=False (message "[NOTRUN] ...") never ran.
            if child.tag == "skipped" and child.get("type") == "pytest.xfail" \
                    and not child.get("message", "").startswith("[NOTRUN]"):
                kind, message = "xfailed", child.get("message", "")
            elif child.tag == "skipped":
                reason = _skip_reason(child)
                kind, message = "skipped", " ".join(
                    part for part in (child.get("message", ""), (child.text or "").strip()[:300])
                    if part)
            elif child.tag in ("failure", "error") and kind == "passed":
                kind, message = ("failed" if child.tag == "failure" else "error",
                                 child.get("message", ""))
        cases.append({"file": case.get("file", ""), "classname": case.get("classname", ""),
                      "name": case.get("name", ""), "kind": kind, "message": message,
                      "reason": reason})
    if not cases:
        return "the JUnit XML holds no test case at all"
    return cases


def _skip_reason(skipped) -> str:
    """The reason a JUnit ``skipped`` element was skipped for, as the test
    gave it: its ``message``, except for a module skipped while it was
    collected, which pytest reports as "collection skipped" with the reason
    in its text, the repr of (path, line, "Skipped: <reason>")."""
    message = skipped.get("message", "")
    if message != "collection skipped":
        return message
    try:
        detail = ast.literal_eval((skipped.text or "").strip())
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return message
    if isinstance(detail, tuple) and detail and isinstance(detail[-1], str) \
            and detail[-1].startswith("Skipped: "):
        return detail[-1][len("Skipped: "):]
    return message


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- round 1 (R5-R2, R5-R3, R5-R9, E5-R24)

#: Where the caller writes the change's diff, and the bead's brief when it
#: has one, inside the review clone: REVIEW_DIR at the clone's top, made
#: fresh by write_review_diff. The clone is throwaway and the files
#: untracked, so they are never committed. Each is a file, not prompt text:
#: the prompt is one argv word (MAX_PROMPT_BYTES). The clone is HEAD's
#: checkout, so a HEAD that tracks anything at or under REVIEW_DIR is
#: refused before anything runs (gate_job._prepare), and the writers never
#: follow a link or reuse a file that is already there (ReviewFileError).
REVIEW_DIR = ".curamoir-review"
REVIEW_DIFF_NAME = "change.diff"
REVIEW_BRIEF_NAME = "brief.md"
REVIEW_DIFF_PATH = f"{REVIEW_DIR}/{REVIEW_DIFF_NAME}"
REVIEW_BRIEF_PATH = f"{REVIEW_DIR}/{REVIEW_BRIEF_NAME}"

#: The largest prompt, in UTF-8 bytes, a reviewer is dispatched with.
#: WHY: fix_step_argv passes the prompt as the single argv word after `-p`,
#: and Linux refuses any one argv string over MAX_ARG_STRLEN (32 pages,
#: 131072 bytes with its NUL) with E2BIG, so every call would fail to start
#: and each lens would be retried into UNAVAILABLE. The bound stays under
#: it with room to spare; the diff and the brief are files
#: (REVIEW_DIFF_PATH, REVIEW_BRIEF_PATH), so only the lens body and a few
#: lines of framing count here.
MAX_PROMPT_BYTES = 120_000

#: The budget estimate's two assumptions (E5-R24, A5): a token is about four
#: bytes of text, and a reviewer writes at most this much before max_turns
#: and the timeout stop it.
CHARS_PER_TOKEN = 4
OUTPUT_ALLOWANCE = 16000

#: How much of a call's stderr the raw output keeps.
STDERR_TAIL_CHARS = 2000


@dataclass(frozen=True)
class Dispatch:
    """One reviewer to run: its lens, the model its tier maps to, that tier's
    name (recorded) and the prompt."""

    lens: object
    model: str
    tier: str
    prompt: str


@dataclass(frozen=True)
class RoundEstimate:
    per_lens: dict
    total_usd: float


@dataclass(frozen=True)
class Round1:
    """The first review round. `round` is ready for record.append_round;
    `raw` keeps every attempt's output per lens (R5-R16: the merge can be
    made again from it); `reasons` says why each UNAVAILABLE lens is."""

    round: dict
    raw: dict
    wall_clock_s: float
    sum_duration_s: float
    cost_usd: object
    usage: dict  # each token field summed, None when any started call did not report it
    unavailable: tuple
    checkout_changed: str
    reasons: dict = field(default_factory=dict)
    #: Every call's spend, in lens then attempt order: {lens, attempt, model,
    #: cap, cost, stop} (round1_spend reads it).
    calls: tuple = ()


def review_prompt(lens, *, bead, base, head, diff_path, brief_path=None) -> str:
    """The reviewer's prompt. The lens body comes last: it ends with the
    output contract, so the contract is the prompt's last section. The lens
    files say "the diff in your brief", so the diff file is named as that.
    The bead's brief, when there is one, is named by its path in the clone
    (`brief_path`, write_review_brief), not embedded: the prompt is one argv
    word, bounded by MAX_PROMPT_BYTES."""
    parts = [
        f"Round 1 review of bead {bead}, lens {lens.name}.",
        f"Your working directory is a clone of HEAD {head}. You have the tools Read, Grep "
        "and Glob only, and no shell, so you cannot run code: evidence tops out at "
        "`walked`. The checkout holds the changed files as they are now; the pre-change "
        "view of a file is not on disk, the diff carries it.",
        f"Scope: the change {base}..{head}. File no finding outside the diff.",
        f"The diff in your brief is the file `{diff_path}`, relative to your working "
        "directory (function context, no colour). Read it in chunks.",
    ]
    if brief_path:
        parts.append(f"The bead's brief is the file `{brief_path}`, relative to your "
                     "working directory. Read it before the diff.")
    parts.append(f"Focus: {lens.name} only \u2014 do not comment on other dimensions.")
    parts.append(lens.body)
    return "\n\n".join(parts)


class ReviewFileError(Exception):
    """A review file could not be written into the review clone, with the
    sentence saying why. Nothing was written outside the clone."""


def write_review_diff(clone_path, base: str, head: str):
    """Write `git diff --function-context BASE HEAD` into the review clone at
    REVIEW_DIFF_PATH; returns (that relative path, its size in bytes).

    It makes REVIEW_DIR itself, with os.mkdir and no exist_ok: anything
    already at that path (a directory, a file, a symlink HEAD checked out)
    is a ReviewFileError, and nothing is written. The file is made inside
    the new directory through directory descriptors with O_EXCL and
    O_NOFOLLOW, so no path component after the clone's root can be a link
    (_open_review_dir)."""
    diff = git(clone_path, "diff", "--function-context", "--no-color", "--no-ext-diff",
               base, head, "--")
    _write_review_file(clone_path, REVIEW_DIFF_NAME, diff, fresh=True)
    return REVIEW_DIFF_PATH, len(diff)


def write_review_brief(clone_path, text: str):
    """Write the bead's brief into the review clone at REVIEW_BRIEF_PATH,
    beside the diff, before any reviewer starts; returns (that relative
    path, its size in bytes).

    REVIEW_DIR is the one write_review_diff made, opened without following
    a link (a symlink there is a ReviewFileError); it is made here, as
    write_review_diff makes it, when it is absent. A brief file already
    there is a ReviewFileError, and nothing is written."""
    data = text.encode("utf-8")
    _write_review_file(clone_path, REVIEW_BRIEF_NAME, data, fresh=False)
    return REVIEW_BRIEF_PATH, len(data)


def _write_review_file(clone_path, name: str, data: bytes, *, fresh: bool) -> None:
    """Create REVIEW_DIR/`name` in the clone, holding `data`. `fresh`: the
    directory must not exist yet. Every failure is a ReviewFileError."""
    relative = f"{REVIEW_DIR}/{name}"
    try:
        with _open_review_dir(clone_path, fresh=fresh) as directory:
            try:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                             | os.O_CLOEXEC, 0o644, dir_fd=directory)
            except FileExistsError as error:
                raise ReviewFileError(
                    f"{relative} is already in the review clone, so it was not overwritten "
                    f"({error})") from error
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
    except ReviewFileError:
        raise
    except OSError as error:
        raise ReviewFileError(f"{relative} could not be written into the review clone: "
                              f"{error}") from error


@contextlib.contextmanager
def _open_review_dir(clone_path, *, fresh: bool):
    """A descriptor on the clone's REVIEW_DIR. The clone's root must be a
    real directory, not a link to one; the review directory is opened
    relative to it with O_NOFOLLOW, so neither can lead out of the clone.
    With `fresh` it is made here and may not exist before; without it, it
    is made when absent and otherwise must be a real directory."""
    root = Path(clone_path)
    try:
        mode = os.lstat(root).st_mode
    except OSError as error:
        raise ReviewFileError(f"the review clone {root} cannot be used: {error}") from error
    if not stat.S_ISDIR(mode):
        raise ReviewFileError(f"the review clone {root} is not a directory (a link or a file), "
                              "so no review file was written")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    clone = os.open(root, flags)
    try:
        try:
            os.mkdir(REVIEW_DIR, 0o755, dir_fd=clone)
        except FileExistsError as error:
            if fresh:
                raise ReviewFileError(
                    f"{REVIEW_DIR} is already in the review clone (HEAD put something there), "
                    "so the gate did not write its review files into it") from error
        try:
            directory = os.open(REVIEW_DIR, flags, dir_fd=clone)
        except OSError as error:
            # ELOOP or ENOTDIR: a link or a file where the directory should be.
            raise ReviewFileError(f"{REVIEW_DIR} in the review clone is not a directory of its "
                                  f"own, so it was not written into ({error})") from error
        try:
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(clone)


def oversized_prompt(dispatches):
    """A refusal sentence when any dispatch's prompt is over MAX_PROMPT_BYTES
    in UTF-8, else None. The caller runs this before anything is dispatched."""
    over = [(d.lens.name, len(d.prompt.encode("utf-8"))) for d in dispatches
            if len(d.prompt.encode("utf-8")) > MAX_PROMPT_BYTES]
    if not over:
        return None
    sizes = ", ".join(f"{name} {size} bytes" for name, size in over)
    return (f"the reviewer prompt is over the {MAX_PROMPT_BYTES}-byte bound ({sizes}), so "
            "it could not be passed as one argument; nothing was dispatched")


def estimate_round1(dispatches, diff_bytes, prices, *, output_allowance_tokens=OUTPUT_ALLOWANCE,
                    chars_per_token=CHARS_PER_TOKEN) -> RoundEstimate:
    """What round 1 will cost, per lens, priced before any dispatch (E5-R24,
    assumption A5): each reviewer reads its prompt and the files it is given
    (`diff_bytes`: the diff's bytes plus the brief file's, which the caller
    adds; bytes over `chars_per_token`) and writes `output_allowance_tokens`.
    It prices ONE attempt per lens.

    This is an estimate and nothing more, and since cm-8ap.29 it is a floor,
    not the bound (Rob, 2026-12-01): plan_caps refuses a round whose per-lens
    share is under it, and each call's hard cap is what bounds the spend.
    It ignores the tokens of the files a reviewer reads and of its turns'
    re-reads: the one real run spent 7.6 times it, so it is kept as A5's
    telemetry (round1_spend). UnknownModel propagates: the caller refuses a
    round it cannot price."""
    per_lens = {}
    for d in dispatches:
        tokens_in = math.ceil((len(d.prompt.encode("utf-8")) + diff_bytes) / chars_per_token)
        per_lens[d.lens.name] = prices.cost(d.model, tokens_in, output_allowance_tokens)
    return RoundEstimate(per_lens, sum(per_lens.values()))


def _share(usd):
    """A share in dollars with enough places that a non-zero one never reads
    $0.00."""
    return "<$0.0001" if 0 < usd < 0.0001 else f"${usd:.4f}"


#: A deep-tier lens's measured cost per KB (1000 bytes) of what it is given
#: to review, the diff and the brief file (Rob, 2026-12-01, cm-8ap.29): the
#: one real gate run spent about $4.3 per deep lens on a 213 KB diff
#: (correctness 4.25, edge_cases 3.83, provenance 4.70), where the one-pass
#: estimate said about $0.6.
DEEP_LENS_USD_PER_DIFF_KB = 0.02


def cents_down(usd) -> float:
    """`usd` rounded DOWN to the cent, so caps made from a pool never add up
    to more than it. The product is first rounded to 6 places, so a float
    a hair under a whole cent (0.07 * 100 = 7.000000000000001, 1.15 * 100
    = 114.99999999999999) is not taken a cent lower than it is."""
    return math.floor(round(usd * 100, 6)) / 100


def round1_floors(dispatches, estimate, diff_bytes) -> dict:
    """Each lens's floor, the least its share may be before plan_caps refuses
    the round (Rob, 2026-12-01, cm-8ap.29). A deep-tier lens's is the
    measured cost of a change this size, DEEP_LENS_USD_PER_DIFF_KB times
    `diff_bytes` in KB (the diff and the brief, as estimate_round1 is
    given), or its one-pass estimate when that is larger; a cheap-tier
    lens's (clarity's) is its one-pass estimate. WHY measured: the one-pass
    estimate was 7.6 times under the one real run's cost, so as a floor it
    passed rounds whose caps would stop every deep reviewer before it
    reported."""
    measured = DEEP_LENS_USD_PER_DIFF_KB * diff_bytes / 1000
    return {d.lens.name: (max(measured, estimate.per_lens[d.lens.name]) if d.tier == "deep"
                          else estimate.per_lens[d.lens.name])
            for d in dispatches}


@dataclass(frozen=True)
class RoundCaps:
    """Round 1's spend plan (plan_caps): what it may spend, the turn
    headroom reserved per lens, each lens's cap (its equal share of the
    rest), each lens's floor (round1_floors), and the refusal sentence, or
    None when every share covers its floor."""

    remaining_usd: float
    headroom: dict
    caps: dict
    floors: dict
    refusal: object = None

    @property
    def headroom_usd(self) -> float:
        return sum(self.headroom.values())


def plan_caps(floors, remaining_usd, headroom, *, exhausted=None, needs="") -> RoundCaps:
    """Round 1's per-lens hard caps, and whether the round may run at all
    (E5-R24 as ruled by Rob, 2026-12-01, cm-8ap.29). The caller runs this
    before run_round1, so a refused round dispatches nothing and spends
    nothing.

    `headroom` is each lens's worst single turn (budget.turn_headroom of the
    lens's model): `--max-budget-usd` is checked after each turn, so a call
    can spend up to one more turn past its cap, and that much is set aside
    per lens below what remains. The rest, the pool, is split equally
    between the lenses, each share rounded down to the cent (cents_down) so
    the caps never add up to more than the pool: each lens's cap. One
    headroom per lens covers its retry too: a retry follows only a call
    that did not stop at its cap and reported what it spent, and gets only
    what is left of the share, so a lens spends at most its share plus one
    turn.

    The round is refused when any lens's share is under its floor
    (`floors`, round1_floors), or is not above $0 (no call can be started
    with no cap). The sentence names what remains, the headroom, and each
    share against its floor, and what this change needs per deep lens
    (`needs`, needs_per_deep_lens's clause). `exhausted`, when given, says why
    nothing remains (the month already at or over its ceiling), and the
    sentence names it beside the $0.00; no figure in it is ever negative."""
    names = list(floors)
    reserved = sum(headroom[name] for name in names)
    pool = remaining_usd - reserved
    share = cents_down(pool / max(1, len(names)))
    caps = dict.fromkeys(names, share)
    floors = dict(floors)
    if share > 0 and all(share >= floors[name] for name in names):
        return RoundCaps(remaining_usd, dict(headroom), caps, floors)
    shown = max(share, 0.0)
    spendable = f"${max(remaining_usd, 0):.2f}" + (f" ({exhausted})" if exhausted else "")
    reserves = ", ".join(f"{name} {_share(headroom[name])}" for name in names)
    against = ", ".join(
        f"{name} {_share(shown)} {'>=' if share > 0 and share >= floors[name] else '<'} "
        f"{_share(floors[name])}" for name in names)
    refusal = (f"round 1 may spend {spendable}, less ${reserved:.2f} reserved as one turn's "
               f"headroom per lens ({reserves}), which leaves each lens a share of "
               f"{_share(shown)}; share against floor: {against}; a share under its floor "
               f"cannot pay for the review{needs}, so nothing was dispatched")
    return RoundCaps(remaining_usd, dict(headroom), caps, floors, refusal)


def needs_per_deep_lens(floors, dispatches) -> str:
    """plan_caps's `needs` clause: what this change needs per deep lens (the
    largest deep floor), so a refused user knows what share, and so what
    gate.per_run_ceiling_usd, the change takes. "" when no lens is deep."""
    deep = [floors[d.lens.name] for d in dispatches if d.tier == "deep"]
    if not deep:
        return ""
    return (f"; this change needs about ${max(deep):.2f} per deep lens "
            f"(${DEEP_LENS_USD_PER_DIFF_KB:.2f} per KB of the diff and brief, measured on the "
            "one real gate run, 2026-12-01)")


def _attempt(call, dispatch, lens_name, floor, blocking):
    """One call and its parse: (attempt dict, parsed report or None, run).

    A call that raises (a refused sandbox, unusable hooks) is a failed
    attempt like any other, with run None: it takes the retry and then the
    UNAVAILABLE path, so one lens's crash never loses the other lenses'
    results (R5-R9). So is any Exception raised while reading the reply
    (run.failure(), run.report_text(), findings.parse_report: a reply
    nested too deeply for `json` raises RecursionError), but its run is
    kept, since the call started and may have spent: a payload that cannot
    be read at all is kept as none (_unreadable_as_none), so the round's
    totals read it as unreported, never as $0. KeyboardInterrupt and
    SystemExit are not Exceptions and still propagate."""
    try:
        run = call(dispatch)
    except Exception as raised:
        return ({"report_text": None, "payload": None, "stderr_tail": "",
                 "failure": _raised(raised)}, None, None)
    parsed = None
    try:
        reason = run.failure()
        text = run.report_text()
        if reason is None:
            try:
                parsed = findings.parse_report(text, lens_name, floor, (), blocking)
            except (findings.ReportError, ValueError) as bad:
                reason = f"report: {bad}"
    except Exception as raised:
        parsed, reason = None, _raised(raised)
        run = _unreadable_as_none(run)
        text = run.report_text()
    stderr = run.run.stderr or ""
    return ({"report_text": text, "payload": run.payload(), "stderr_tail": stderr[-STDERR_TAIL_CHARS:],
             "failure": reason}, parsed, run)


def _raised(error) -> str:
    return f"raised {type(error).__name__}: {error}"


def _unreadable_as_none(run):
    """`run`, or, when its payload cannot be read without raising, the same
    run with no stdout, so every later accessor (the raw output, the token
    and cost totals) sees no payload instead of raising again."""
    try:
        run.payload()
    except Exception:
        return fix_step.ReviewStepRun(replace(run.run, stdout=""), run.wall_clock_s)
    return run


#: The prompt-cache counts, which a call that used no cache may leave out.
_CACHE_FIELDS = ("cache_creation_input_tokens", "cache_read_input_tokens")


def _usage(run):
    """A call's token counts by the sweep's rule (sweep_job._counts): an
    absent or null cache count is 0, as the API omits or nulls it for a
    call that used no cache; any other field is there only when the
    payload reported it as a usable number (ReviewStepRun.usage). So a
    missing or unusable input_tokens or output_tokens, and a cache count
    that is present but unusable, stay unreported."""
    usage = run.usage()
    payload = run.payload()
    reported = payload.get("usage") if payload else None
    if isinstance(reported, dict):
        for name in _CACHE_FIELDS:
            if reported.get(name) is None:
                usage[name] = 0
    return usage


def _total(runs, names):
    """The sum of the token counts `names` over the calls that started, or
    None (unreported) when any of those calls reported no usable count for
    one of them (_usage: an absent cache count is 0, not unreported), or
    none started.

    WHY None rather than a partial sum or 0: the same rule as the round's
    cost_usd. A total that silently leaves out a call that reported nothing
    reads as complete, and a 0 reads as a free round. A call that never
    started (or raised) spent nothing and does not make the total None."""
    started = [r for r in runs if r is not None and r.run.started]
    if not started:
        return None
    total = 0
    for run in started:
        usage = _usage(run)
        if any(n not in usage for n in names):
            return None
        total += sum(usage[n] for n in names)
    return total


class _Calls:
    """The reviewer calls running now, by worker thread, so that a stopped
    round can kill them (run_round1, "Stopping").

    `started` is run_in_group's `on_start` hook: it runs in the worker's
    thread with the `claude` process. `done` forgets the thread's process
    once its call has returned. `stop` marks the round stopped and kills
    every registered process group; a process that registers after it is
    killed at once, so a call racing the stop cannot slip through."""

    def __init__(self):
        self._lock = threading.Lock()
        self._running = {}
        self._stopped = threading.Event()

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    def started(self, process):
        with self._lock:
            self._running[threading.get_ident()] = process
            if self._stopped.is_set():
                _kill_group(process)

    def done(self):
        with self._lock:
            self._running.pop(threading.get_ident(), None)

    def stop(self):
        with self._lock:
            self._stopped.set()
            for process in self._running.values():
                _kill_group(process)


def _kill_group(process):
    # Only a process not yet reaped: once reaped, its id could name a
    # group that is no longer ours. Gone already (ProcessLookupError) or
    # not ours (PermissionError): nothing of ours to kill.
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)


def _lens_entry_of(dispatch, attempts, parsed, runs):
    seconds = sum(r.duration_s() if r.duration_s() is not None else r.wall_clock_s
                  for r in runs if r is not None)
    entry = {
        "model": dispatch.model, "tier": dispatch.tier, "mode": "review",
        "tokens_in": _total(runs, ("input_tokens", "cache_creation_input_tokens",
                                    "cache_read_input_tokens")),
        "tokens_out": _total(runs, ("output_tokens",)),
        "duration_s": seconds, "status": "ok" if parsed else "UNAVAILABLE", "skip_rule": None,
        "findings": [], "closures": [], "closure_rejected": [], "unaccounted": [],
        "downgrades_refused": [], "prose_unfiled": [],
    }
    if parsed:
        entry.update(findings=[{**f, "status": "open"} for f in parsed["findings"]],
                     closure_rejected=parsed["closure_rejected"], unaccounted=parsed["unaccounted"],
                     downgrades_refused=parsed["downgrades_refused"],
                     prose_unfiled=parsed["prose_unfiled"])
    return entry


def spent_by(run, cap):
    """What one reviewer call counts as having spent against its lens's
    share, for the retry's cap (Rob, 2026-12-01, cm-8ap.29): $0 when no
    process was started (run None: the call raised before it launched
    `claude`, as a refused sandbox or unusable hooks do; or not
    `run.run.started`), the payload's `total_cost_usd` when it gave a usable
    one, and otherwise the whole `cap`.

    The rule, as Rob ruled it on Task 7's review: the spend bound wins over
    the retry. A call that started and reported no cost (a crash with no
    JSON, a timeout, a payload that cannot be read) may have spent anything
    up to its cap plus a turn, so it counts as the whole share and gets NO
    retry; its lens is UNAVAILABLE with that reason shown. A retry given
    more than is left of the share could take the lens past its bound. The
    sweep counts an unreported scan the same way (sweep_job.spent_on)."""
    if run is None or not run.run.started:
        return 0.0
    cost = run.cost_usd()
    return cost if cost is not None else cap


def run_round1(sandbox, dispatches, *, head, n, run_review=fix_step.run_review_step, runner,
               timeout, max_turns, caps, blocking=findings.BLOCKING_LENSES,
               floor=findings.DEFAULT_FLOOR, claude=None, kept=None,
               kept_calls=None) -> Round1:
    """Dispatch every lens at once on the one HEAD (R5-R2), retry a lens
    once if its call crashed or its report could not be used and record it
    UNAVAILABLE on a second failure (R5-R9), merge the open sets
    deterministically (R5-R3) and build the round for the record.
    `run_review` is the tests' seam.

    The caps (Rob, 2026-12-01, cm-8ap.29). `caps` maps each lens's name to
    its share (plan_caps), its first call's `--max-budget-usd`. The spend
    bound wins over the retry: a retry gets that share less what the first
    call spent, rounded down to the cent (spent_by: a call that started and
    reported no cost counts as the whole share, so it is never retried);
    when nothing above $0 is left, there is no retry and the lens is
    UNAVAILABLE with that reason (Round1.reasons). A call that stopped at its
    own turn limit or budget cap (ReviewStepRun.stop_reason) is never
    retried: it is UNAVAILABLE at once, its reason naming the limit, since
    the same call at the same HEAD would reach the same limit again. Each
    call's cap, cost and stop are kept in `Round1.calls` (round1_spend);
    `kept_calls`, when given, is a dict that receives each lens's list of
    them as they are made, as `kept` receives the attempts, so a stopped
    round's spend can still be written.

    A reviewer is read-only. After the round, each call's sandbox snapshot
    (taken before that call started) is compared with the sandbox: git's
    own files, `.gitattributes` and any nested `.git` (verify_git_state),
    and every other work-tree path, ignored ones included, but for
    REVIEW_DIFF_PATH and REVIEW_BRIEF_PATH (tree_changes). If anything
    changed, the findings stand and `checkout_changed` names what (the
    first call that saw a change; the reviewers share one clone, so which
    reviewer made it is not known). Nothing outside the clone is checked.

    Stopping. Any BaseException reaching this thread (Terminated from
    termination.TerminationSignals, KeyboardInterrupt, or one a call
    raised) stops the round, as gate/mutations._run_all stops its run:
    every running call's process group is killed (SIGKILL), through the
    `on_start` hook each call hands run_review (git_guard.run_in_group
    calls it with the `claude` process), no call or retry starts after
    it, the pool is shut down with its queued work cancelled, and the
    exception is re-raised once the workers have returned. A killed call
    returns as a non-zero exit, so its worker ends at once. `kept`, when
    given, is a dict that receives each lens's attempts as they finish
    (lens name -> list, as Round1.raw), so a caller can still write the
    finished attempts' raw output when the round is stopped.

    """
    started, clock = _now(), time.monotonic()
    calls = _Calls()
    kept = {} if kept is None else kept
    kept_calls = {} if kept_calls is None else kept_calls

    def call(dispatch, cap):
        try:
            return run_review(sandbox, dispatch.prompt, dispatch.model, timeout=timeout,
                              max_turns=max_turns, max_budget_usd=cap,
                              runner=runner, claude=claude, on_start=calls.started)
        finally:
            calls.done()

    def review(dispatch):
        name, attempts, runs, parsed, why, spend = dispatch.lens.name, [], [], None, None, []
        kept[name] = attempts
        kept_calls[name] = spend
        share = cap = caps[name]
        for number in (1, 2):  # the first call, and one retry at the same HEAD
            if calls.stopped:
                break
            attempt, parsed, run = _attempt(lambda d, cap=cap: call(d, cap), dispatch, name,
                                            floor, blocking)
            attempts.append(attempt)
            runs.append(run)
            stop = run.stop_reason() if run is not None else None
            spend.append({"lens": name, "attempt": number, "model": dispatch.model,
                          "cap": cap, "cost": run.cost_usd() if run is not None else None,
                          "stop": stop})
            if parsed:
                break
            if stop is not None:
                why = (f"{attempt['failure']}, so it was not retried: a call stopped at its "
                       "own limit is never retried")
                break
            if number == 1:
                spent = spent_by(run, cap)
                cap = cents_down(share - spent)
                if cap <= 0:
                    what = (f"spent ${spent:.4f}" if run is not None and run.cost_usd()
                            is not None else "reported no cost, so counts as all of it")
                    why = (f"{attempt['failure']}, and no retry: of the lens's "
                           f"{_share(share)} share the first call {what}, which leaves "
                           "nothing above $0 (the spend bound wins over the retry)")
                    break
        return name, attempts, runs, parsed, why, spend

    pool = ThreadPoolExecutor(max_workers=max(1, len(dispatches)))
    try:
        futures = [pool.submit(review, dispatch) for dispatch in dispatches]
        # As each finishes, not in order: a call that raised a BaseException
        # stops the round at once, not when the lenses before it are done.
        for future in as_completed(futures):
            future.result()
        results = [future.result() for future in futures]
    except BaseException:
        calls.stop()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    wall = time.monotonic() - clock

    lenses, raw, reasons, runs_all, open_sets, spent = {}, {}, {}, [], {}, []
    for dispatch, (name, attempts, runs, parsed, why, spend) in zip(dispatches, results,
                                                                    strict=True):
        lenses[name] = _lens_entry_of(dispatch, attempts, parsed, runs)
        raw[name] = attempts
        runs_all.extend(runs)
        spent.extend(spend)
        if parsed:
            open_sets[name] = parsed["open_set"]
        else:
            reasons[name] = why or attempts[-1]["failure"]

    changed = ""
    for run in runs_all:
        if run is None or run.run.git_state is None:
            continue
        state = run.run.git_state
        moved = verify_git_state(state)
        parts = [f"{c.label} {c.change}" for c in moved]
        named = {c.label for c in moved} | {REVIEW_DIFF_PATH, REVIEW_BRIEF_PATH}
        files = [p for p in tree_changes(state) if p not in named]
        if files:
            parts.append("work-tree path(s) added, removed or changed: " + ", ".join(files))
        if parts:
            changed = "; ".join(parts)
            break

    merged = findings.merge_round(open_sets, blocking)
    merge = {k: merged[k] for k in ("fix_list", "deferred", "deduped", "grouped")}
    started_runs = [r for r in runs_all if r is not None and r.run.started]
    costs = [r.cost_usd() for r in started_runs]
    usage = {name: _total(runs_all, (name,)) for name in fix_step._TOKEN_FIELDS}
    round_ = {"n": n, "kind": "review", "head": head, "started": started, "ended": _now(),
              "lenses": lenses, "merge": merge}
    return Round1(round=round_, raw=raw, wall_clock_s=wall,
                  sum_duration_s=sum(e["duration_s"] for e in lenses.values()),
                  cost_usd=None if any(c is None for c in costs) else sum(costs), usage=usage,
                  unavailable=tuple(reasons), checkout_changed=changed, reasons=reasons,
                  calls=tuple(spent))


def round1_spend(calls, plan, estimate, *, cost_usd, reasons, stopped=False) -> dict:
    """Round 1's spend beside the record (Rob, 2026-12-01, cm-8ap.29; the
    record's own lens and round keys are §11's and unchanged): what
    gate_job writes as ``round-2/spend.json``. `calls` is Round1.calls (or,
    for a `stopped` round, what run_round1's `kept_calls` received),
    `cost_usd` the round's total (None when unknown) and `reasons` why
    each UNAVAILABLE lens is (Round1.reasons; empty for a stopped round).

    Per call: its lens, attempt, model, cap, cost (None when unreported),
    stop (fix_step.MAX_BUDGET, MAX_TURNS or None), overshoot and the
    headroom reserved for its lens. The overshoot is the cost less the cap
    for a call stopped at its budget cap, and None for any other. An
    overshoot over the lens's headroom makes the round's spend `degraded`,
    with `why` naming each: the pre-check's headroom assumed no turn costs
    more (budget.turn_headroom), so the round spent more than it reserved,
    and this is how that assumption (A5) is checked on every run. So does a
    budget-stopped call that reported no cost: its overshoot is unknown.
    Then the round's totals, each lens's floor and the one-pass estimate
    (kept as A5 telemetry)."""
    rows, why = [], []
    for spent in calls:
        headroom = plan.headroom[spent["lens"]]
        overshoot = None
        if spent["stop"] == fix_step.MAX_BUDGET:
            if spent["cost"] is None:
                why.append(f"{spent['lens']} attempt {spent['attempt']} stopped at its "
                           f"{_share(spent['cap'])} cap and reported no cost, so its "
                           "overshoot is unknown")
            else:
                overshoot = spent["cost"] - spent["cap"]
                if overshoot > headroom:
                    why.append(f"{spent['lens']} attempt {spent['attempt']} overshot its "
                               f"{_share(spent['cap'])} cap by {_share(overshoot)}, over "
                               f"its {_share(headroom)} headroom")
        rows.append({**spent, "overshoot": overshoot, "headroom": headroom})
    overshoots = [c["overshoot"] for c in rows if c["overshoot"] is not None]
    return {
        "calls": rows,
        "totals": {"remaining_usd": plan.remaining_usd, "headroom_usd": plan.headroom_usd,
                   "caps_usd": sum(plan.caps.values()), "cost_usd": cost_usd,
                   "overshoot_usd": sum(overshoots)},
        "estimate": {"total_usd": estimate.total_usd, "per_lens": dict(estimate.per_lens)},
        "floors": dict(plan.floors),
        "caps": dict(plan.caps),
        "headroom": dict(plan.headroom),
        "reasons": dict(reasons),
        "stopped": stopped,
        "degraded": bool(why),
        "why": "; ".join(why) or None,
    }


def stopped_cost(calls):
    """A stopped round's cost so far: the sum of its calls' reported costs,
    or None when any call reported none (it may have spent anything, as
    Round1.cost_usd reads it)."""
    costs = [c["cost"] for c in calls]
    return None if any(c is None for c in costs) else sum(costs)
