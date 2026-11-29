"""gate/mutations.py and gate/worktrees.py (cm-8ap.19): the mutation runner.

Spec R5-R30 to R5-R34 and R5-R38 to R5-R44, §10 bead 4 (v1.15): a planted
surviving mutation is reported green and a planted selection that runs no
test INCONCLUSIVE, both with no model; a killed run leaves no worktree; the
hosted path runs without an OS sandbox while the local path refuses without
one. Every run here is real: real git worktrees, real pytest, and on the
local runner the real OS sandbox (bwrap or sandbox-exec), so "red", "green"
and "inconclusive" are what the runner reads from a real selection.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from curamoir import doctor, green_gate
from curamoir.config import LOCAL_RUNNER, Runner, RunnerKind
from curamoir.gate import mutation_list, mutations, worktrees
from tests.os_sandbox_stand_in import Absent

HOSTED = Runner(RunnerKind.HOSTED)
PYTEST = f"{sys.executable} -m pytest -q -p no:cacheprovider"

CORE = textwrap.dedent('''\
    def classify(spec):
        if spec.get("slos"):
            return "gate"
        return "api"
''')
TESTS = textwrap.dedent('''\
    from pkg.core import classify


    def test_gate():
        assert classify({"slos": [1]}) == "gate"


    def test_weak():
        assert classify({}) in ("api", "gate", None)


    def test_slow():
        import time
        time.sleep(float(__import__("os").environ.get("SLOW", "0")))
''')


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    _git(root.parent, "init", "-q", "-b", "main", str(root))
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test")
    (root / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "pkg" / "core.py").write_text(CORE, encoding="utf-8")
    (root / "tests" / "test_core.py").write_text(TESTS, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return root


def block(*entries):
    return "".join(textwrap.dedent(e) for e in entries)


KILLED = f'''\
    - path: src/pkg/core.py
      locate: {{anchor: "def classify("}}
      mutation: invert_condition
      expect_red: "{PYTEST} tests/test_core.py::test_gate"
      behaviour: "a manifest with SLOs is a gate"
'''
SURVIVES = f'''\
    - path: src/pkg/core.py
      locate: {{lines: [4, 4]}}
      mutation: return_constant
      expect_red: "{PYTEST} tests/test_core.py::test_weak"
'''
RUNS_NOTHING = f'''\
    - path: src/pkg/core.py
      locate: {{lines: [4, 4]}}
      mutation: return_constant
      expect_red: "{PYTEST} tests/test_core.py -k matches_nothing"
'''


def run(repo, text, runner=LOCAL_RUNNER, cap=2, timeout=120, notices=None):
    head = _git(repo, "rev-parse", "HEAD")
    return mutations.run_mutations(repo, text, base=head, head=head, runner=runner, cap=cap,
                                   timeout=timeout, notices=notices)


def no_worktrees_left(repo):
    listed = _git(repo, "worktree", "list", "--porcelain")
    return listed.count("worktree ") == 1 and not any(
        (worktrees.worktrees_root(repo)).rglob("mutation-*"))


# --- the acceptance cases --------------------------------------------------------

def test_a_killed_mutation_is_red_a_surviving_one_green_and_an_empty_selection_inconclusive(
        repo):
    results = run(repo, block(KILLED, SURVIVES, RUNS_NOTHING))

    assert [r.result for r in results] == ["red", "green", "inconclusive"]
    assert [r.index for r in results] == [1, 2, 3] and {r.total for r in results} == {3}
    red, green, empty = results
    assert "1 of 1 test(s) failed" in red.reason
    assert "survived" in green.reason and "src/pkg/core.py lines 4-4" in green.reason
    assert green.diff.splitlines()[-2:] == ['-    return "api"', "+    return None"]
    assert "no test ran" in empty.reason
    assert no_worktrees_left(repo)
    # The user's checkout is never touched (R5-R34).
    assert (repo / "src" / "pkg" / "core.py").read_text(encoding="utf-8") == CORE
    assert _git(repo, "status", "--porcelain") == ""


def test_a_green_quotes_its_behaviour(repo):
    (green,) = run(repo, block(SURVIVES + '      behaviour: "an empty spec is api"\n'))

    assert green.result == "green" and "'an empty spec is api'" in green.reason


def test_a_selection_that_fails_unmutated_is_inconclusive(repo):
    (result,) = run(repo, block(f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "{sys.executable} -c 'import sys; sys.exit(1)'"
    '''))

    assert result.result == "inconclusive"
    assert "does not pass unmutated (exit 1)" in result.reason


@pytest.mark.parametrize(("code", "expected"), [(1, "red"), (2, "inconclusive"),
                                                (0, "green")])
def test_a_command_that_is_not_pytest_is_read_by_its_exit_code(repo, code, expected):
    # Passes unmutated (core.py returns "api"), then exits `code` with the
    # mutation (return None).
    script = ("import sys, pkg.core as c; r = c.classify({}); "
              f"sys.exit(0 if r == 'api' else {code})")
    (result,) = run(repo, block(f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "{sys.executable} -c \\"{script}\\""
    '''))

    assert result.result == expected, result.reason


def test_an_entry_that_no_longer_fits_the_code_is_stale_and_the_rest_still_run(repo):
    results = run(repo, block(KILLED.replace('anchor: "def classify("', 'anchor: "def gone("'),
                              KILLED))

    assert [r.result for r in results] == ["stale", "red"]
    assert "not one" in results[0].reason


def test_a_path_through_a_symlink_is_stale_and_nothing_outside_is_written(repo, tmp_path):
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1 == 1\n", encoding="utf-8")
    (repo / "src" / "link.py").symlink_to(outside)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "a link")

    (result,) = run(repo, block(f'''\
        - path: src/link.py
          locate: {{lines: [1, 1]}}
          mutation: swap_operator
          expect_red: "{PYTEST} tests/test_core.py::test_gate"
    '''))

    assert result.result == "stale" and "symlink" in result.reason
    assert outside.read_text(encoding="utf-8") == "x = 1 == 1\n"


def test_a_timed_out_selection_is_inconclusive(repo, monkeypatch):
    monkeypatch.setenv("SLOW", "5")
    monkeypatch.setattr(green_gate, "_INHERITED", (*green_gate._INHERITED, "SLOW"))
    (result,) = run(repo, block(f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "{PYTEST} tests/test_core.py::test_slow"
    '''), timeout=1)

    assert result.result == "inconclusive" and "timed out after 1s" in result.reason


# --- isolation (R5-R44) --------------------------------------------------------

def test_the_local_runner_refuses_without_an_os_sandbox(repo, monkeypatch):
    monkeypatch.setattr(green_gate, "OS_SANDBOX", Absent())

    with pytest.raises(mutations.SandboxMissing, match="no OS sandbox"):
        run(repo, block(KILLED))
    assert not worktrees.worktrees_root(repo).exists()


def test_the_hosted_runner_runs_without_an_os_sandbox(repo, monkeypatch):
    monkeypatch.setattr(green_gate, "OS_SANDBOX", Absent())

    results = run(repo, block(KILLED, SURVIVES), runner=HOSTED)

    assert [r.result for r in results] == ["red", "green"]


def test_the_selection_imports_the_worktrees_code_not_the_checkouts(repo):
    """sandbox_environment puts the worktree first on PYTHONPATH: the
    mutation is in the worktree only, and it is what the selection sees."""
    (result,) = run(repo, block(KILLED))

    assert result.result == "red"
    assert "assert 'api' == 'gate'" in result.output_tail


# --- the cap (R5-R40) ----------------------------------------------------------------

@pytest.mark.parametrize(("runner", "configured", "explicit", "cores", "cap"), [
    (LOCAL_RUNNER, 2, False, 16, 2),
    (LOCAL_RUNNER, 5, True, 1, 5),
    (HOSTED, 2, False, 4, 4),
    (HOSTED, 2, False, 32, 8),
    (HOSTED, 3, True, 16, 3),
    (HOSTED, 12, True, 16, 8),
])
def test_the_worktree_cap(monkeypatch, runner, configured, explicit, cores, cap):
    monkeypatch.setattr(os, "cpu_count", lambda: cores)

    assert worktrees.max_parallel(runner, configured, explicit) == cap


def test_no_more_than_the_cap_run_at_once(repo, monkeypatch):
    monkeypatch.setenv("SLOW", "1")
    monkeypatch.setattr(green_gate, "_INHERITED", (*green_gate._INHERITED, "SLOW"))
    slow = f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "{PYTEST} tests/test_core.py::test_slow"
    '''
    running, peak, lock = 0, 0, __import__("threading").Lock()
    original = mutations._Groups.run

    def counting(self, *args, **kwargs):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        try:
            return original(self, *args, **kwargs)
        finally:
            with lock:
                running -= 1

    monkeypatch.setattr(mutations._Groups, "run", counting)
    started = time.monotonic()
    results = run(repo, block(slow, slow, slow, slow), cap=2)

    assert len(results) == 4 and peak <= 2
    # Two at a time, each about two seconds (baseline and mutant): about 4 s,
    # not 8 s one by one, and not 2 s all at once.
    elapsed = time.monotonic() - started
    assert 3.5 < elapsed < 7.5, elapsed


# --- the lifecycle (R5-R41, R5-R42) ------------------------------------------------

DRIVER = textwrap.dedent('''\
    import sys
    from curamoir import green_gate
    from curamoir.config import LOCAL_RUNNER
    from curamoir.gate import mutations
    # The selection sleeps for SLOW seconds; let it through the allowlist.
    green_gate._INHERITED = (*green_gate._INHERITED, "SLOW")
    repo, head, text = sys.argv[1], sys.argv[2], open(sys.argv[3]).read()
    mutations.run_mutations(repo, text, base=head, head=head, runner=LOCAL_RUNNER, cap=2,
                            timeout=120)
''')


def _start_a_slow_run(repo, tmp_path):
    slow = f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "{PYTEST} tests/test_core.py::test_slow"
    '''
    listing = tmp_path / "block.yaml"
    listing.write_text(block(slow, slow), encoding="utf-8")
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER, encoding="utf-8")
    env = dict(os.environ, SLOW="60")
    env.pop("PYTEST_ADDOPTS", None)
    process = subprocess.Popen([sys.executable, str(driver), str(repo),
                                _git(repo, "rev-parse", "HEAD"), str(listing)], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return process


def _wait_for_worktrees(repo, count, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(list(worktrees.worktrees_root(repo).rglob("mutation-*"))) >= count:
            return
        time.sleep(0.1)
    raise AssertionError("the run never made its worktrees")


def test_a_terminated_run_kills_its_selections_and_leaves_no_worktree(repo, tmp_path):
    process = _start_a_slow_run(repo, tmp_path)
    _wait_for_worktrees(repo, 2)
    time.sleep(1)       # the selections are running

    process.send_signal(signal.SIGTERM)
    process.wait(timeout=30)

    assert process.returncode != 0
    assert no_worktrees_left(repo)
    assert worktrees.orphans(repo) == []


def test_a_run_killed_outright_is_an_orphan_doctor_and_the_next_run_report(repo, tmp_path):
    process = _start_a_slow_run(repo, tmp_path)
    _wait_for_worktrees(repo, 1)
    # While it lives it is not an orphan: its owner lock is held.
    assert worktrees.orphans(repo) == []

    process.send_signal(signal.SIGKILL)
    process.wait(timeout=30)

    (orphan,) = worktrees.orphans(repo)
    assert orphan[1] == worktrees.STANDALONE
    owner = json.loads((orphan[0] / worktrees.OWNER_FILE).read_text(encoding="utf-8"))
    assert owner["pid"] == process.pid
    (repo / ".curamoir").mkdir()
    found = [f for f in doctor.diagnose(repo, tools={"ast-grep": True, "bd": True, "gh": True,
                                                     "claude": True})
             if f.check == "worktrees"]
    assert [f.level for f in found] == ["warning"]
    assert str(orphan[0]) in found[0].detail
    notices = []
    run(repo, block(KILLED), notices=notices.append)
    assert notices == [worktrees.ORPHAN_SENTENCE.format(path=orphan[0], scope="standalone")]


def test_doctor_reports_no_orphan_without_one(repo):
    (repo / ".curamoir").mkdir()

    found = [f for f in doctor.diagnose(repo, tools={}) if f.check == "worktrees"]

    assert [(f.level, f.detail) for f in found] == [("ok", "no orphan R5 worktrees")]


def test_worktrees_live_under_the_git_common_dir_never_the_working_tree(repo):
    root = worktrees.worktrees_root(repo)

    assert root == (repo / ".git" / "r5-worktrees").resolve()
    with worktrees.RunWorktrees(repo, "cm-x", base="0" * 40,
                                head=_git(repo, "rev-parse", "HEAD")) as trees:
        path = trees.add()
        assert path.parent.parent == root / "cm-x"
        assert path.name == "mutation-1" and (path / "src" / "pkg" / "core.py").is_file()
        other = worktrees.RunWorktrees(repo, "cm-x", base="0" * 40, head="0" * 40)
        assert other.run_id != trees.run_id
    assert not path.exists() and trees.removed == [str(path)]


def test_a_parent_swapped_for_a_symlink_during_the_baseline_is_not_followed(repo, tmp_path):
    """The baseline runs the repository's code, which may write in its
    worktree: a parent directory replaced by a link to elsewhere before the
    mutation is written is refused, and nothing outside is touched."""
    outside = tmp_path / "elsewhere"
    (outside / "pkg").mkdir(parents=True)
    (outside / "pkg" / "core.py").write_text(CORE, encoding="utf-8")
    swap = ("import os, shutil; shutil.move('src', 'src.moved'); "
            f"os.symlink({str(outside)!r}, 'src')")
    (result,) = run(repo, block(f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "{sys.executable} -c \\"{swap}\\""
    '''), runner=HOSTED)

    assert result.result == "inconclusive"
    assert "could not be written" in result.reason
    assert (outside / "pkg" / "core.py").read_text(encoding="utf-8") == CORE



# --- correctness review, round 1 ------------------------------------------------

def test_a_files_line_endings_are_kept(repo):
    (repo / "src" / "pkg" / "core.py").write_bytes(CORE.replace("\n", "\r\n").encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "crlf")
    head = _git(repo, "rev-parse", "HEAD")
    with worktrees.RunWorktrees(repo, None, base=head, head=head) as trees:
        path = trees.add()
        entry = mutation_list.parse_entries(textwrap.dedent(SURVIVES))[0]
        groups = mutations._Groups()
        mutations._run_entry(repo, entry, 1, path, True, 60, groups)
        written = (path / "src" / "pkg" / "core.py").read_bytes()
    assert written.count(b"\r\n") == 4 and b"return None\r\n" in written


def test_a_fifo_put_in_place_of_the_file_does_not_hang_the_write(repo, tmp_path):
    swap = "import os; os.remove('src/pkg/core.py'); os.mkfifo('src/pkg/core.py')"
    (result,) = run(repo, block(f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "{sys.executable} -c \\"{swap}\\""
    '''), runner=HOSTED, timeout=30)

    assert result.result == "inconclusive" and "could not be written" in result.reason


def test_a_sandbox_that_cannot_confine_refuses_before_any_worktree(repo, monkeypatch):
    class Broken(Absent):
        def wrap(self, argv, **kwargs):
            return list(argv)

    monkeypatch.setattr(green_gate, "OS_SANDBOX", Broken())

    with pytest.raises(mutations.SandboxMissing):
        run(repo, block(KILLED))
    assert not worktrees.worktrees_root(repo).exists()


def test_a_cleanup_failure_after_the_entries_keeps_their_results(repo, monkeypatch):
    real = worktrees.RunWorktrees.__exit__

    def fail(self, *exc):
        real(self, *exc)
        raise worktrees.CleanupError("worktrees could not be removed: planted")

    monkeypatch.setattr(worktrees.RunWorktrees, "__exit__", fail)

    with pytest.raises(mutations.CleanupFailed) as caught:
        run(repo, block(KILLED))
    assert [r.result for r in caught.value.results] == ["red"]


def test_a_probe_never_creates_a_lock_and_a_starting_run_is_not_an_orphan(repo):
    head = _git(repo, "rev-parse", "HEAD")
    root = worktrees.worktrees_root(repo)
    (root / "standalone" / ".20261125T000000Z-1-abc.starting").mkdir(parents=True)
    bare = root / "standalone" / "20261125T000000Z-2-def"
    bare.mkdir()

    found = worktrees.orphans(repo)

    assert [path for path, _ in found] == [bare]
    assert not (bare / worktrees.OWNER_LOCK).exists()
    with worktrees.RunWorktrees(repo, None, base=head, head=head) as trees:
        assert trees.directory.exists() and trees.directory not in [p for p, _ in
                                                                      worktrees.orphans(repo)]


# --- edge-cases review, round 1 --------------------------------------------------

@pytest.mark.parametrize("launch", [
    "env -u NOTHING {py} -m pytest", "{py} -X dev -m pytest", "{py} -W error -m pytest",
    "timeout -s KILL 60 {py} -m pytest", "{py} -B -m pytest",
])
def test_pytest_is_recognised_however_it_is_launched(repo, launch):
    """No command line is parsed: PYTEST_ADDOPTS reaches pytest behind any
    wrapper, so an all-skipped selection is inconclusive, never green."""
    command = launch.format(py=sys.executable) + " -q -p no:cacheprovider " \
        "tests/test_core.py -k matches_nothing"
    (result,) = run(repo, block(f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "{command}"
    '''), runner=HOSTED)

    assert result.result == "inconclusive" and "no test ran" in result.reason


def test_a_command_that_only_names_pytest_is_read_by_its_exit_code(repo):
    """A `make pytest` target, a tox env called pytest: the word is not the
    program, the command is left as written, and no JUnit file appears."""
    script = ("import sys, pkg.core as c; r = c.classify({}); "
              "sys.exit(0 if r == 'api' else 1)")
    (result,) = run(repo, block(f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "{sys.executable} -c \\"{script}\\" pytest"
    '''))

    assert result.result == "red" and "exit 1" in result.reason


def test_a_wrapped_pytest_that_runs_no_test_is_inconclusive(repo):
    (result,) = run(repo, block(f'''\
        - path: src/pkg/core.py
          locate: {{lines: [4, 4]}}
          mutation: return_constant
          expect_red: "env A=1 {PYTEST} tests/test_core.py -k matches_nothing"
    '''))

    assert result.result == "inconclusive" and "no test ran" in result.reason


def test_a_byte_order_mark_is_kept_and_the_file_still_parses(repo):
    (repo / "src" / "pkg" / "core.py").write_text("﻿" + CORE, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bom")
    head = _git(repo, "rev-parse", "HEAD")
    with worktrees.RunWorktrees(repo, None, base=head, head=head) as trees:
        path = trees.add()
        entry = mutation_list.parse_entries(textwrap.dedent(SURVIVES))[0]
        result = mutations._run_entry(repo, entry, 1, path, True, 60, mutations._Groups())
        written = (path / "src" / "pkg" / "core.py").read_text(encoding="utf-8")
    assert result.result == "green"
    assert written.startswith("﻿") and "return None" in written


def test_a_file_that_is_not_utf8_is_inconclusive_not_drift(repo):
    (repo / "src" / "pkg" / "core.py").write_bytes(b"# -*- coding: latin-1 -*-\nx = '\xe9'\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "latin-1")

    (result,) = run(repo, block(SURVIVES.replace("[4, 4]", "[2, 2]")), runner=HOSTED)

    assert result.result == "inconclusive" and "is not UTF-8" in result.reason


def test_the_output_kept_is_the_tail_read_from_the_end(tmp_path):
    with open(tmp_path / "out", "w+b") as handle:
        handle.write(b"x" * 1_000_000 + b"END")
        assert mutations._read(handle).endswith("END")
        assert len(mutations._read(handle)) == 4 * mutations.OUTPUT_TAIL


def test_a_clean_run_does_not_prune_the_users_other_worktrees(repo, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    _git(repo, "worktree", "add", "--detach", str(elsewhere))
    import shutil
    shutil.rmtree(elsewhere)        # gone for now: unmounted media, say

    run(repo, block(KILLED))

    assert str(elsewhere) in _git(repo, "worktree", "list", "--porcelain")



def test_a_finishing_run_is_never_seen_as_an_orphan(repo, monkeypatch):
    """Every unlink of the run's own files happens out of the probes' sight."""
    head = _git(repo, "rev-parse", "HEAD")
    seen, real = [], os.unlink

    def spying(path, *args, **kwargs):
        real(path, *args, **kwargs)
        seen.append(worktrees.orphans(repo))

    with worktrees.RunWorktrees(repo, None, base=head, head=head) as trees:
        trees.add()
        monkeypatch.setattr(os, "unlink", spying)
    monkeypatch.setattr(os, "unlink", real)
    assert seen and all(found == [] for found in seen)



# --- provenance review, round 1 ------------------------------------------------

FIXTURE_TESTS = textwrap.dedent('''\
    import pytest
    from pkg.core import classify


    @pytest.fixture
    def api():
        assert classify({}) == "api"     # an error in the fixture, not a failure


    def test_uses_api(api):
        pass


    @pytest.mark.skip(reason="off")
    def test_skipped():
        assert classify({}) == "api"
''')


def _with_fixture_tests(repo):
    (repo / "tests" / "test_fixture.py").write_text(FIXTURE_TESTS, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture tests")


def test_a_mutant_that_only_errors_is_inconclusive_not_red(repo):
    _with_fixture_tests(repo)

    (result,) = run(repo, block(SURVIVES.replace("tests/test_core.py::test_weak",
                                                 "tests/test_fixture.py::test_uses_api")))

    assert result.result == "inconclusive"
    assert "did not show a failure (pytest exit 1)" in result.reason


def test_a_selection_whose_every_test_is_skipped_is_inconclusive(repo):
    _with_fixture_tests(repo)

    (result,) = run(repo, block(SURVIVES.replace("tests/test_core.py::test_weak",
                                                 "tests/test_fixture.py::test_skipped")))

    assert result.result == "inconclusive" and "no test ran" in result.reason


def test_the_file_replaced_during_the_baseline_is_not_written(repo):
    swap = ("import os; open('new.py', 'w').write('REPLACED = 1'); "
            "os.replace('new.py', 'src/pkg/core.py')")
    seen = {}
    real = mutations._write_no_follow

    def spying(worktree, relative, text, checked):
        try:
            real(worktree, relative, text, checked)
        finally:
            seen["after"] = (worktree / relative).read_text(encoding="utf-8")

    import unittest.mock
    with unittest.mock.patch.object(mutations, "_write_no_follow", spying):
        (result,) = run(repo, block(f'''\
            - path: src/pkg/core.py
              locate: {{lines: [4, 4]}}
              mutation: return_constant
              expect_red: "{sys.executable} -c \\"{swap}\\""
        '''), runner=HOSTED)

    assert result.result == "inconclusive"
    assert "changed after it was checked" in result.reason
    assert seen["after"] == "REPLACED = 1"


def test_the_gates_clone_is_made_in_the_run_directory_and_goes_with_it(repo):
    """cm-afyh: the clone a gate runs round 0 in is the run's, beside its
    worktrees under the git common directory, so it is under the owner lock
    and outside the system temporary directory; it is a checkout of the
    commit asked for, and leaving the run removes it even where a test run
    left a directory locked."""
    head = _git(repo, "rev-parse", "HEAD")
    with worktrees.RunWorktrees(repo, "cm-x", base=head, head=head) as trees:
        sandbox = trees.clone(head)
        assert sandbox.path.parent.parent == trees.directory
        assert trees.directory.parent == worktrees.worktrees_root(repo) / "cm-x"
        assert sandbox.base == head
        assert (sandbox.path / "src" / "pkg" / "core.py").read_text(encoding="utf-8") == CORE
        locked = sandbox.path / "locked"
        (locked / "deeper").mkdir(parents=True)
        locked.chmod(0o000)
    assert not trees.directory.exists()
    assert worktrees.orphans(repo) == []
    assert list((worktrees.worktrees_root(repo) / "cm-x").iterdir()) == []


def test_a_clone_that_cannot_be_made_is_a_worktree_error_and_leaves_nothing(repo):
    head = _git(repo, "rev-parse", "HEAD")
    with worktrees.RunWorktrees(repo, None, base=head, head=head) as trees:
        with pytest.raises(worktrees.WorktreeError, match="a clone could not be made"):
            trees.clone("no-such-ref")
        assert trees.clones == []
        assert sorted(p.name for p in trees.directory.iterdir()) == sorted(
            [worktrees.OWNER_LOCK, worktrees.OWNER_FILE])


def test_a_clone_neither_made_nor_removed_is_reported_not_hidden(repo, monkeypatch):
    """prepare_sandbox only warns when it cannot remove what a failed clone
    left. The run does not know that directory as a clone, so leaving
    looks for it: here it is removed (a locked directory in it and all);
    in the next test's way, when it cannot be, the run directory stays an
    orphan rather than going under a dot name nothing reports."""
    head = _git(repo, "rev-parse", "HEAD")
    real = worktrees.prepare_sandbox

    def made_then_refused(source, base_ref, parent=None, **kwargs):
        sandbox = real(source, base_ref, parent=parent, **kwargs)
        (sandbox.path / "locked" / "deeper").mkdir(parents=True)
        (sandbox.path / "locked").chmod(0o000)
        raise worktrees.GitGuardError("the clone did not come out as documented")

    monkeypatch.setattr(worktrees, "prepare_sandbox", made_then_refused)
    with worktrees.RunWorktrees(repo, "cm-x", base=head, head=head) as trees:
        with pytest.raises(worktrees.WorktreeError, match="a clone could not be made"):
            trees.clone(head)
        (left,) = [p for p in trees.directory.iterdir() if p.is_dir()]
        assert trees.clones == []
    assert not left.exists() and not trees.directory.exists()
    assert list((worktrees.worktrees_root(repo) / "cm-x").iterdir()) == []

    monkeypatch.setattr(worktrees, "remove_tree", _refuse_to_remove)
    with pytest.raises(worktrees.CleanupError, match="could not be removed; delete it by hand"), \
            worktrees.RunWorktrees(repo, "cm-x", base=head, head=head) as trees, \
            pytest.raises(worktrees.WorktreeError):
        trees.clone(head)
    monkeypatch.undo()
    assert worktrees.orphans(repo) == [(trees.directory, "cm-x")]
    assert list((worktrees.worktrees_root(repo) / "cm-x").iterdir()) == [trees.directory]
    worktrees.remove_tree(trees.directory)


def test_a_symlink_in_the_run_directory_is_not_taken_for_a_leftover(repo, tmp_path):
    """Leaving the run looks for directories it did not make; a symlink to
    one is not one of them (remove_tree refuses a symlink, so it would turn
    a clean run into a CleanupError), and what it names is never touched."""
    head = _git(repo, "rev-parse", "HEAD")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept\n", encoding="utf-8")
    with worktrees.RunWorktrees(repo, "cm-x", base=head, head=head) as trees:
        (trees.directory / "link").symlink_to(outside, target_is_directory=True)
    assert not trees.directory.exists()
    assert (outside / "kept").read_text(encoding="utf-8") == "kept\n"


def test_a_run_directory_that_cannot_be_listed_still_ends_the_run(repo, monkeypatch):
    """If the run directory cannot be listed when the run leaves, the run
    still removes what it made and lets its lock go; the listing's OSError
    does not escape __exit__."""
    head = _git(repo, "rev-parse", "HEAD")
    with worktrees.RunWorktrees(repo, "cm-x", base=head, head=head) as trees:
        sandbox = trees.clone(head)

        def unlistable(self):
            raise OSError("listing refused")

        monkeypatch.setattr(type(trees.directory), "iterdir", unlistable)
    monkeypatch.undo()
    assert not sandbox.path.exists() and not trees.directory.exists()
    assert worktrees.orphans(repo) == []


def _refuse_to_remove(root, what="the sandbox"):
    raise worktrees.GitGuardError(f"{what} at {root} could not be removed; delete it by hand")


def test_the_orphan_sentence_says_what_to_do_when_removal_is_refused():
    sentence = worktrees.ORPHAN_SENTENCE.format(path="/r/run", scope="cm-x")

    assert "git worktree remove --force" in sentence and "git worktree prune" in sentence
    assert "chmod -R u+rwx" in sentence


def test_a_clone_that_cannot_be_removed_is_a_cleanup_error_and_stays_an_orphan(
        repo, monkeypatch):
    """What is left is reported, never hidden: the run directory keeps its
    name, so once the lock is let go it is an orphan doctor names."""
    head = _git(repo, "rev-parse", "HEAD")

    def refuse(self):
        raise worktrees.GitGuardError("the sandbox at X could not be removed; delete it by hand")

    with pytest.raises(worktrees.CleanupError, match="could not be removed; delete it by hand"), \
            worktrees.RunWorktrees(repo, "cm-x", base=head, head=head) as trees:
        sandbox = trees.clone(head)
        monkeypatch.setattr(type(sandbox), "cleanup", refuse)
    monkeypatch.undo()
    assert worktrees.orphans(repo) == [(trees.directory, "cm-x")]
    assert sandbox.path.is_dir()
    sandbox.cleanup()


def test_a_run_killed_outright_leaves_its_clone_in_an_orphan_doctor_reports(repo, tmp_path):
    """SIGKILL: nothing of the run's cleans up. The clone is then inside a
    run directory whose lock is free, which doctor reports."""
    ready = tmp_path / "ready"
    script = tmp_path / "hold.py"
    script.write_text(textwrap.dedent(f"""
        import sys, time
        from pathlib import Path
        from curamoir.gate import worktrees
        head = sys.argv[2]
        with worktrees.RunWorktrees(sys.argv[1], "cm-x", base=head, head=head) as trees:
            sandbox = trees.clone(head)
            Path({str(ready)!r}).write_text(str(sandbox.path))
            time.sleep(600)
        """), encoding="utf-8")
    process = subprocess.Popen([sys.executable, str(script), str(repo),
                                _git(repo, "rev-parse", "HEAD")])
    try:
        deadline = time.monotonic() + 60
        while not ready.exists() or not ready.read_text():
            assert time.monotonic() < deadline and process.poll() is None
            time.sleep(0.05)
        clone = ready.read_text()
        assert worktrees.orphans(repo) == []
    finally:
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=30)

    ((orphan, scope),) = worktrees.orphans(repo)
    assert scope == "cm-x" and os.path.commonpath([clone, str(orphan)]) == str(orphan)
    assert os.path.isdir(clone)
    (repo / ".curamoir").mkdir()
    found = [f for f in doctor.diagnose(repo, tools={"ast-grep": True, "bd": True, "gh": True,
                                                     "claude": True})
             if f.check == "worktrees"]
    assert [f.level for f in found] == ["warning"] and str(orphan) in found[0].detail


def test_a_worktree_that_cannot_be_removed_is_a_cleanup_error_and_prunes(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD")
    calls, real = [], worktrees.git

    def recording(repo_, *args, **kwargs):
        calls.append(args[:2])
        return real(repo_, *args, **kwargs)

    monkeypatch.setattr(worktrees, "git", recording)
    with pytest.raises(worktrees.CleanupError, match="could not be removed"), \
            worktrees.RunWorktrees(repo, None, base=head, head=head) as trees:
        path = trees.add()
        _git(repo, "worktree", "lock", str(path))   # remove --force then refuses
    assert ("worktree", "prune") in calls
    _git(repo, "worktree", "unlock", str(path))
    _git(repo, "worktree", "remove", "--force", str(path))
