"""The git-safety layer under the sweep's review step (cm-fkd.3, E3-R2).

Three subjects: the hardened `git()` every git command here runs through;
the sandbox, the disposable clone of the pinned base commit that the fix
step runs in instead of the user's checkout (the decision recorded on
cm-fkd.3); and the snapshot that holds a sandbox's `.git` and work tree to
what they were before the fix step.

Every test runs real git on repositories made in `tmp_path`; the planted
programs (fsmonitor, filter drivers, a slow `git`) write a marker file, and
the assertion is that the marker never appears.
"""

import os
import re
import signal
import stat
import subprocess
import sys
import time
import unicodedata

import pytest

from curamoir import git_guard
from curamoir.git_guard import (
    GitGuardError,
    git,
    prepare_sandbox,
    resolve_base,
    snapshot_git_state,
    tree_changes,
    verify_git_state,
)


def run(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True).stdout


def git_repo(tmp_path, files, name="plain"):
    """A one-commit repository holding `files` (path -> text or bytes)."""
    repo = tmp_path / name
    for path, content in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        data = content if isinstance(content, bytes) else content.encode("utf-8")
        (repo / path).write_bytes(data)
    for command in (["init", "--initial-branch=main"],
                    ["config", "user.email", "test@example.invalid"],
                    ["config", "user.name", "test"], ["add", "-A"], ["commit", "-m", "base"]):
        subprocess.run(["git", *command], cwd=repo, check=True, capture_output=True)
    return repo


def planted(tmp_path, name="ran"):
    """A program that touches a marker: (program, marker)."""
    marker = tmp_path / name
    program = tmp_path / f"{name}.sh"
    program.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n", encoding="utf-8")
    program.chmod(0o755)
    return program, marker


@pytest.fixture
def sandboxes(tmp_path):
    """Where this test's sandboxes are made, so a test can see that none is left."""
    parent = tmp_path / "sandboxes"
    parent.mkdir()
    return parent


# --- git hardening ---------------------------------------------------------------------

def test_git_runs_without_the_repos_fsmonitor_and_hooks(tmp_path):
    """core.fsmonitor names a program git runs to refresh the index, which
    `git diff` against the working tree does."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    program, marker = planted(tmp_path)
    run(repo, "config", "core.fsmonitor", str(program))
    (repo / "m.py").write_text("x = 2\n", encoding="utf-8")

    git(repo, "diff", "HEAD")
    git(repo, "status")

    assert not marker.exists()


def test_git_drops_inherited_git_environment(tmp_path, monkeypatch):
    """A GIT_DIR, GIT_WORK_TREE or GIT_CONFIG_PARAMETERS in the environment
    the runner was started from (a git hook, a CI step) would point every
    command here at another repository or plant config; git() drops them."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    other = git_repo(tmp_path, {"n.py": "y = 1\n"}, name="other")
    program, marker = planted(tmp_path)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.fsmonitor'='{program}'")
    (repo / "m.py").write_text("x = 2\n", encoding="utf-8")

    top = git(repo, "rev-parse", "--show-toplevel").decode().strip()
    git(repo, "diff", "HEAD")

    assert os.path.realpath(top) == os.path.realpath(repo)
    assert not marker.exists()


def test_git_reads_no_global_or_system_config(tmp_path, monkeypatch):
    """The user's ~/.gitconfig can define filters, fsmonitor and includes too;
    nothing here needs it, so it is not read."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[sweep]\n\tmarker = global\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    assert "global" in run(repo, "config", "--get", "sweep.marker")

    listing = git(repo, "config", "--list", "--show-origin").decode()

    assert "sweep.marker" not in listing


def test_git_never_descends_into_a_submodule(tmp_path):
    """diff.ignoreSubmodules=all is part of the hardening: a nested repository
    is never opened by a git command run here."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})

    listing = git(repo, "config", "--get", "diff.ignoreSubmodules").decode().strip()

    assert listing == "all"


def test_git_never_runs_an_ext_transport(tmp_path):
    """An `ext::` URL is a command git runs as its transport. A repository's
    config can name one as a remote and allow it (`protocol.allow`,
    `protocol.ext.allow`): the shape a planted clone config would take. The
    hardening's `protocol.ext.allow=never` outranks that, so it never runs.
    The control: the same repository's own git does run it. (No runner git
    call in the clone uses a transport after the fix step, so this is
    defence in depth.)"""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    # Not planted(): its `cat` would wait on the transport's open stdin.
    marker = tmp_path / "ran"
    program = tmp_path / "transport.sh"
    program.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
    program.chmod(0o755)
    run(repo, "config", "protocol.allow", "always")
    run(repo, "config", "protocol.ext.allow", "always")
    run(repo, "remote", "add", "planted", f"ext::{program}")
    subprocess.run(["git", "ls-remote", "planted"], cwd=repo, env=git_guard.scrubbed_environment(),
                   capture_output=True, stdin=subprocess.DEVNULL, timeout=60)
    assert marker.exists(), "the control: an allowed ext:: transport runs"
    marker.unlink()

    with pytest.raises(GitGuardError, match="git ls-remote"):
        git(repo, "ls-remote", "planted")

    assert not marker.exists()


def test_git_names_a_failure(tmp_path):
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})

    with pytest.raises(GitGuardError, match="git cat-file"):
        git(repo, "cat-file", "blob", "HEAD:absent.py")


def slow_git(tmp_path):
    """A stand-in `git` that starts a grandchild which writes a marker after
    two seconds, then sleeps itself: a hung git with a helper process."""
    marker = tmp_path / "late"
    script = tmp_path / "slow-git"
    script.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys, time\n"
        f"subprocess.Popen(['/bin/sh', '-c', 'sleep 2; touch {marker}'])\n"
        "time.sleep(30)\n",
        encoding="utf-8")
    script.chmod(0o755)
    return script, marker


def test_git_is_bounded_and_its_whole_process_group_is_killed(tmp_path, monkeypatch):
    script, marker = slow_git(tmp_path)
    monkeypatch.setattr(git_guard, "GIT", str(script))
    started = time.monotonic()

    with pytest.raises(GitGuardError, match="did not finish within 1 second"):
        git(tmp_path, "status", timeout=1)
    time.sleep(3)

    assert time.monotonic() - started < 15
    assert not marker.exists(), "the grandchild outlived the timeout"


def test_on_start_gets_the_running_process_in_the_file_backed_path_too(tmp_path):
    """run_in_group(tail_bytes=...) keeps on_start's contract: the hook gets
    the Popen once it has started and before the wait, so another thread can
    kill the group (gate/rounds.run_round1); the wait then returns as for
    any other exit. The hook kills the group itself here: without the call
    the sleep runs into the timeout."""
    seen = []

    def hook(process):
        seen.append((type(process), process.poll()))
        os.killpg(process.pid, signal.SIGKILL)

    started = time.monotonic()
    done = git_guard.run_in_group([sys.executable, "-c", "import time; time.sleep(60)"],
                                  cwd=str(tmp_path), env=dict(os.environ), timeout=20,
                                  tail_bytes=1024, on_start=hook)

    assert seen == [(subprocess.Popen, None)]  # running when the hook was called
    assert done.returncode == -signal.SIGKILL
    assert time.monotonic() - started < 15


def test_resolve_base_refuses_an_option_and_a_non_commit(tmp_path):
    """`--output=<file>` as a revision made `git diff` write a file."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    target = tmp_path / "zz"

    with pytest.raises(GitGuardError, match="looks like an option"):
        resolve_base(repo, f"--output={target}")
    with pytest.raises(GitGuardError, match="does not name a commit"):
        resolve_base(repo, "no-such-branch")
    with pytest.raises(GitGuardError, match="does not name a commit"):
        resolve_base(repo, "HEAD:m.py")
    assert not target.exists()
    assert re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", resolve_base(repo, "main"))


# --- the sandbox -----------------------------------------------------------------------

def test_the_sandbox_is_a_fresh_clone_of_the_base_with_none_of_the_owners_git_setup(
        tmp_path, sandboxes):
    """The owner's hooks, fsmonitor, include.path and filter drivers live in
    the source's .git, which a clone does not copy; the empty template keeps
    git's own sample hooks and info/exclude out too."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n", ".gitattributes": "*.py filter=owner\n"})
    program, marker = planted(tmp_path)
    run(repo, "config", "core.fsmonitor", str(program))
    run(repo, "config", "include.path", "../owner.gitconfig")
    (repo / "owner.gitconfig").write_text(f"[filter \"owner\"]\n\tsmudge = {program}\n"
                                          f"\tclean = {program}\n", encoding="utf-8")
    (repo / ".git" / "hooks" / "post-checkout").write_text(f"#!/bin/sh\n{program}\n")
    (repo / ".git" / "hooks" / "post-checkout").chmod(0o755)
    base = run(repo, "rev-parse", "HEAD").strip()

    with prepare_sandbox(repo, "HEAD", parent=sandboxes) as sandbox:
        assert sandbox.base == base and sandbox.source == str(repo)
        assert os.path.realpath(sandbox.path) != os.path.realpath(repo)
        dot = sandbox.path / ".git"
        assert not (dot / "hooks").exists() and not (dot / "info").exists()
        config = (dot / "config").read_text(encoding="utf-8")
        for absent in ("include", "fsmonitor", "filter", "hooksPath"):
            assert absent not in config
        assert run(sandbox.path, "rev-parse", "HEAD").strip() == base
        assert run(sandbox.path, "status", "--porcelain").strip() == ""
        assert (sandbox.path / "m.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not marker.exists()


def test_uncommitted_and_ignored_files_in_the_source_stay_out_of_the_sandbox(
        tmp_path, sandboxes):
    """The sandbox is the committed base and nothing else: a venv, a local
    edit or an untracked file in the user's checkout is not the base, and the
    lint, the agent and the review never see it."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n", ".gitignore": ".venv/\n"})
    (repo / ".venv" / "lib").mkdir(parents=True)
    (repo / ".venv" / "lib" / "requests.py").write_text("y = 1\n", encoding="utf-8")
    (repo / "m.py").write_text("x = 'local edit'\n", encoding="utf-8")
    (repo / "scratch.py").write_text("z = 1\n", encoding="utf-8")

    with prepare_sandbox(repo, "HEAD", parent=sandboxes) as sandbox:
        assert sorted(p.name for p in sandbox.path.iterdir()) == [".git", ".gitignore", "m.py"]
        assert (sandbox.path / "m.py").read_text(encoding="utf-8") == "x = 1\n"


def test_the_sandbox_is_removed_on_exit_on_error_and_by_cleanup(tmp_path, sandboxes):
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})

    with prepare_sandbox(repo, "HEAD", parent=sandboxes) as sandbox:
        assert sandbox.path.is_dir()
    assert list(sandboxes.iterdir()) == []

    with pytest.raises(RuntimeError), prepare_sandbox(repo, "HEAD", parent=sandboxes):
        raise RuntimeError("the runner failed")
    assert list(sandboxes.iterdir()) == []

    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    sandbox.cleanup()
    sandbox.cleanup()
    assert list(sandboxes.iterdir()) == []


@pytest.mark.parametrize("base", ["--upload-pack=touch x", "no-such-branch"])
def test_a_bad_base_makes_no_sandbox(tmp_path, sandboxes, base):
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})

    with pytest.raises(GitGuardError):
        prepare_sandbox(repo, base, parent=sandboxes)
    assert list(sandboxes.iterdir()) == []


def test_a_source_that_is_not_a_repository_top_makes_no_sandbox(tmp_path, sandboxes):
    repo = git_repo(tmp_path, {"sub/m.py": "x = 1\n"})
    plain = tmp_path / "not-a-repo"
    plain.mkdir()

    for source in (repo / "sub", plain):
        with pytest.raises(GitGuardError):
            prepare_sandbox(source, "HEAD", parent=sandboxes)
    assert list(sandboxes.iterdir()) == []


def test_a_linked_worktree_is_a_source_like_any_other(tmp_path, sandboxes):
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    (repo / "m.py").write_text("x = 2\n", encoding="utf-8")
    run(repo, "commit", "-qam", "two")
    worktree = tmp_path / "wt"
    run(repo, "worktree", "add", "--detach", str(worktree), "HEAD~1")
    assert (worktree / ".git").is_file()

    with prepare_sandbox(worktree, "HEAD", parent=sandboxes) as sandbox:
        assert sandbox.base == run(worktree, "rev-parse", "HEAD").strip()
        assert (sandbox.path / "m.py").read_text(encoding="utf-8") == "x = 1\n"
        assert (sandbox.path / ".git").is_dir()


def test_a_shallow_source_gives_a_shallow_sandbox_at_its_base(tmp_path, sandboxes):
    """Only the base tree is read (the diff, `ls-tree`, `grep` at the base),
    so a shallow clone of a shallow source is enough."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    (repo / "m.py").write_text("x = 2\n", encoding="utf-8")
    run(repo, "commit", "-qam", "two")
    shallow = tmp_path / "shallow"
    run(tmp_path, "clone", "--quiet", "--depth", "1", f"file://{repo}", str(shallow))

    with prepare_sandbox(shallow, "HEAD", parent=sandboxes) as sandbox:
        assert run(sandbox.path, "rev-parse", "--is-shallow-repository").strip() == "true"
        assert (sandbox.path / "m.py").read_text(encoding="utf-8") == "x = 2\n"


def test_a_base_that_no_branch_reaches_is_fetched_into_the_sandbox(tmp_path, sandboxes):
    """A clone copies branches and tags; a detached commit, the base of a
    sweep run from a detached checkout, is fetched by its SHA."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    run(repo, "checkout", "-q", "--detach")
    (repo / "m.py").write_text("x = 'detached'\n", encoding="utf-8")
    run(repo, "commit", "-qam", "detached")
    detached = run(repo, "rev-parse", "HEAD").strip()
    run(repo, "checkout", "-q", "main")

    with prepare_sandbox(repo, detached, parent=sandboxes) as sandbox:
        assert sandbox.base == detached
        assert (sandbox.path / "m.py").read_text(encoding="utf-8") == "x = 'detached'\n"


def test_submodules_are_not_initialised_in_the_sandbox(tmp_path, sandboxes):
    """A stated limit: a submodule is an empty directory in the sandbox, so a
    fix inside one cannot be made — and a file written there anyway is
    invisible to git, which the work-tree manifest catches (tree_changes)."""
    sub = git_repo(tmp_path, {"s.txt": "s\n"}, name="sub")
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    run(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub),
        "vendor/sub")
    run(repo, "commit", "-qm", "submodule")

    with prepare_sandbox(repo, "HEAD", parent=sandboxes) as sandbox:
        assert list((sandbox.path / "vendor" / "sub").iterdir()) == []
        state = snapshot_git_state(sandbox)
        (sandbox.path / "vendor" / "sub" / "new.py").write_text("x = 1\n", encoding="utf-8")

        assert git(sandbox.path, "status", "--porcelain", "--ignored").strip() == b""
        assert tree_changes(state) == ("vendor/sub/new.py",)


def test_show_reads_the_base_commit_not_the_work_tree(tmp_path, sandboxes):
    repo = git_repo(tmp_path, {".curamoir/principles.md": "base\n"})

    with prepare_sandbox(repo, "HEAD", parent=sandboxes) as sandbox:
        (sandbox.path / ".curamoir" / "principles.md").write_text("edited\n")
        (sandbox.path / "new.md").write_text("new\n")

        assert sandbox.show(".curamoir/principles.md") == b"base\n"
        assert sandbox.show("new.md") is None
        assert sandbox.show("-p") is None


def test_the_patch_carries_exactly_the_paths_asked_for_binary_safe(tmp_path, sandboxes):
    """How an accepted change leaves the sandbox: `git apply` of the patch in
    another clone of the base reproduces those paths, deletions and binary
    content included, and nothing else."""
    blob = bytes(range(256)) * 4
    repo = git_repo(tmp_path, {"a.py": "a = 1\n", "b.py": "b = 1\n", "c.bin": blob,
                               "d.py": "d = 1\n"})

    with prepare_sandbox(repo, "HEAD", parent=sandboxes) as sandbox:
        (sandbox.path / "a.py").write_text("a = 2\n", encoding="utf-8")
        (sandbox.path / "b.py").unlink()
        (sandbox.path / "c.bin").write_bytes(blob[::-1])
        (sandbox.path / "d.py").write_text("d = 'not accepted'\n", encoding="utf-8")
        before = git(sandbox.path, "status", "--porcelain")

        patch = sandbox.patch(("a.py", "b.py", "c.bin"))

        assert git(sandbox.path, "status", "--porcelain") == before
        assert sandbox.patch(()) == b""

    target = tmp_path / "target"
    run(tmp_path, "clone", "--quiet", str(repo), str(target))
    subprocess.run(["git", "apply", "--index", "-"], cwd=target, input=patch, check=True)
    assert (target / "a.py").read_text() == "a = 2\n"
    assert not (target / "b.py").exists()
    assert (target / "c.bin").read_bytes() == blob[::-1]
    assert (target / "d.py").read_text() == "d = 1\n"


#: Root ignores permission bits, so a locked directory locks nothing for it.
needs_permissions = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                                       reason="root ignores permission bits")


@needs_permissions
@pytest.mark.parametrize("mode", [0o000, 0o555])
def test_cleanup_removes_a_clone_holding_a_directory_the_agent_locked(tmp_path, sandboxes,
                                                                      mode):
    """And never changes the mode of anything a symlink in it points at."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o500)
    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    (sandbox.path / "link").symlink_to(outside)
    locked = sandbox.path / "locked"
    (locked / "deeper").mkdir(parents=True)
    (locked / "deeper" / "f.py").write_text("x\n", encoding="utf-8")
    (locked / "deeper").chmod(mode)
    locked.chmod(mode)
    try:
        sandbox.cleanup()

        assert list(sandboxes.iterdir()) == []
        assert stat.S_IMODE(outside.stat().st_mode) == 0o500
    finally:
        for path in (locked, locked / "deeper", outside):
            if os.path.lexists(path):
                path.chmod(0o755)


def _open_descriptors():
    return len(os.listdir("/dev/fd"))


def _swap_on_first_look(monkeypatch, victim, target):
    """From now until monkeypatch.undo(), the first os.lstat or os.open of
    a path named like `victim` renames it to `<victim>-real` and leaves a
    symlink to `target` in its place. Returns the list the swap is noted
    in."""
    real_lstat, real_open = os.lstat, os.open
    swapped = []

    def swap_first(path):
        if not swapped and os.path.basename(os.fsdecode(path)) == victim.name:
            swapped.append(path)
            os.rename(str(victim), str(victim) + "-real")
            os.symlink(str(target), str(victim))

    def lstat(path, *args, **kwargs):
        result = real_lstat(path, *args, **kwargs)
        swap_first(path)  # after the look: the race cleanup must not lose
        return result

    def opener(path, *args, **kwargs):
        swap_first(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "open", opener)
    return swapped


@needs_permissions
@pytest.mark.parametrize("mode", [0o755, 0o000])
def test_cleanup_never_follows_a_directory_swapped_for_a_symlink(tmp_path, sandboxes,
                                                                 monkeypatch, mode):
    """A process left in the sandbox can swap a directory for a symlink
    between cleanup's look at it and its chmod. The swap is made to win:
    at cleanup's first stat or open of `victim`. Whatever the symlink
    names keeps its mode."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o500)
    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    victim = sandbox.path / "victim"
    victim.mkdir()
    victim.chmod(mode)
    swapped = _swap_on_first_look(monkeypatch, victim, outside)
    try:
        try:
            sandbox.cleanup()
        finally:
            monkeypatch.undo()

        assert swapped
        assert stat.S_IMODE(outside.stat().st_mode) == 0o500
        assert list(sandboxes.iterdir()) == []
    finally:
        outside.chmod(0o755)
        real = sandbox.path / "victim-real"
        if os.path.lexists(real):
            real.chmod(0o755)
            sandbox.cleanup()


@needs_permissions
def test_cleanup_removes_what_is_under_a_directory_it_never_loosened(tmp_path, sandboxes,
                                                                     monkeypatch):
    """cm-ti8. A locked directory moved aside at cleanup's first look is
    never seen by the pass that loosens directories, so the removal meets
    it at mode 000 with a read-only directory and a file under it. All of
    it goes, and a file of the same name in the directory the symlink
    names stays."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    outside = tmp_path / "outside"
    (outside / "deeper").mkdir(parents=True)
    (outside / "deeper" / "f.py").write_text("kept\n", encoding="utf-8")
    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    victim = sandbox.path / "victim"
    (victim / "deeper").mkdir(parents=True)
    (victim / "deeper" / "f.py").write_text("x\n", encoding="utf-8")
    (victim / "deeper").chmod(0o555)
    victim.chmod(0o000)
    swapped = _swap_on_first_look(monkeypatch, victim, outside)
    before = _open_descriptors()
    try:
        try:
            sandbox.cleanup()
        finally:
            monkeypatch.undo()

        assert swapped
        assert list(sandboxes.iterdir()) == []
        assert (outside / "deeper" / "f.py").read_text(encoding="utf-8") == "kept\n"
        assert _open_descriptors() == before  # every parent it opened is closed
    finally:
        real = sandbox.path / "victim-real"
        if os.path.lexists(real):
            real.chmod(0o755)
            (real / "deeper").chmod(0o755)
            sandbox.cleanup()


@needs_permissions
def test_cleanup_says_so_when_unlisted_directories_nest_too_deep(tmp_path, sandboxes,
                                                                 monkeypatch):
    """Each directory the loosening pass never saw is removed by a call
    nested in its parent's, so a chain of them deeper than the
    interpreter's stack cannot all go. Cleanup says the sandbox could not
    be removed, as for anything else left; it does not raise
    RecursionError. The pass is made to see nothing, standing in for
    directories made after it."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    chain = [sandbox.path / "d"]
    for _ in range(399):
        chain.append(chain[-1] / "d")
    chain[-1].mkdir(parents=True)
    for directory in reversed(chain):
        directory.chmod(0o000)
    monkeypatch.setattr(os, "walk", lambda *args, **kwargs: iter(()))
    try:
        with pytest.raises(GitGuardError, match="could not be removed"):
            sandbox.cleanup()
    finally:
        monkeypatch.undo()
        for directory in chain:
            if os.path.lexists(directory):
                directory.chmod(0o755)
        sandbox.cleanup()
    assert list(sandboxes.iterdir()) == []


@needs_permissions
def test_cleanup_removes_an_unlisted_directory_without_following_a_swapped_parent(
        tmp_path, sandboxes, monkeypatch):
    """The directory above an unlisted one is swapped for a symlink after
    the handler loosened it and before it is removed. The removal reaches
    it by name from a parent opened without following a symlink, so what
    has the same name in the directory the symlink names stays, and
    cleanup says the sandbox could not be removed."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    outside = tmp_path / "outside"
    (outside / "victim").mkdir(parents=True)
    (outside / "victim" / "f.py").write_text("kept\n", encoding="utf-8")
    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    above = sandbox.path / "above"
    victim = above / "victim"
    victim.mkdir(parents=True)
    (victim / "f.py").write_text("x\n", encoding="utf-8")
    victim.chmod(0o000)
    moved = sandbox.path / "above-real"
    remove_unlisted = git_guard._remove_unlisted
    swapped = []

    def swap_then_remove(root, tried, path):
        if not swapped:
            swapped.append(path)
            os.rename(str(above), str(moved))
            os.symlink(str(outside), str(above))
        return remove_unlisted(root, tried, path)

    # the loosening pass sees nothing: victim is first met by the removal
    monkeypatch.setattr(os, "walk", lambda *args, **kwargs: iter(()))
    monkeypatch.setattr(git_guard, "_remove_unlisted", swap_then_remove)
    before = _open_descriptors()
    try:
        with pytest.raises(GitGuardError, match="could not be removed"):
            sandbox.cleanup()

        assert swapped == [str(victim)]
        assert _open_descriptors() == before  # the refused reach leaves none open
        assert (outside / "victim" / "f.py").read_text(encoding="utf-8") == "kept\n"
    finally:
        monkeypatch.undo()
        if os.path.lexists(moved / "victim"):
            (moved / "victim").chmod(0o755)
        sandbox.cleanup()
    assert list(sandboxes.iterdir()) == []


@needs_permissions
def test_cleanup_tries_a_directory_it_cannot_loosen_once(tmp_path, sandboxes, monkeypatch):
    """A directory that stays unopenable (no fchmodat without follow, or
    another user's) is handed to the nested removal once, not again each
    time that removal fails to open it."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    locked = sandbox.path / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    remove_unlisted = git_guard._remove_unlisted
    calls = []

    def counted(root, tried, path):
        calls.append(path)
        return remove_unlisted(root, tried, path)

    monkeypatch.setattr(git_guard, "_loosen", lambda parent, name: None)
    monkeypatch.setattr(git_guard, "_remove_unlisted", counted)
    try:
        with pytest.raises(GitGuardError, match="could not be removed"):
            sandbox.cleanup()

        assert calls == [str(locked)]
    finally:
        monkeypatch.undo()
        locked.chmod(0o755)
        sandbox.cleanup()
    assert list(sandboxes.iterdir()) == []


@needs_permissions
def test_cleanup_loosens_the_parent_of_a_directory_it_could_not_look_at(tmp_path, sandboxes,
                                                                        monkeypatch):
    """A directory that can be listed but not searched (mode 400), not
    seen by the loosening pass: the removal lists it and then cannot look
    at what it holds. The handler loosens it, as the parent of what
    failed, and the whole sandbox goes."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    listed = sandbox.path / "listed"
    (listed / "child").mkdir(parents=True)
    (listed / "child" / "f.py").write_text("x\n", encoding="utf-8")
    listed.chmod(0o400)
    monkeypatch.setattr(os, "walk", lambda *args, **kwargs: iter(()))
    try:
        try:
            sandbox.cleanup()
        finally:
            monkeypatch.undo()

        assert list(sandboxes.iterdir()) == []
    finally:
        if os.path.lexists(listed):
            listed.chmod(0o755)
            sandbox.cleanup()


@pytest.mark.parametrize("function, error", [
    (os.open, FileNotFoundError(2, "No such file or directory")),
    (os.path.islink, OSError("Cannot call rmtree on a symbolic link")),
    (os.open, (PermissionError, PermissionError(13, "Permission denied"), None)),
], ids=["gone", "a-symlink", "exc-info-before-3.12"])
def test_only_a_refused_open_or_listing_is_removed_by_the_handler(tmp_path, monkeypatch,
                                                                  function, error):
    """rmtree's handler removes a directory itself only when the open or
    listing was refused for want of permission. Any other failure there,
    and the exc_info tuple the handler is given before 3.12, is left for
    remove_tree's last check: the directory stays and the nested removal
    is not started. Each pair is what 3.12's rmtree reports: os.open for a
    directory that has gone, os.path.islink for one now a symlink."""
    root = tmp_path / "root"
    directory = root / "d"
    directory.mkdir(parents=True)
    calls = []
    monkeypatch.setattr(git_guard, "_remove_unlisted", lambda *args: calls.append(args))

    git_guard._retry_removal(str(root), set(), function, str(directory), error)

    assert calls == []
    assert directory.is_dir()


@needs_permissions
def test_make_removable_skips_a_path_it_cannot_reach_without_following(tmp_path):
    """A component above the directory to loosen that is gone, or is now
    a symlink, is skipped without an error (remove_tree's last check
    reports what is left), and what the symlink names keeps its mode."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    (outside / "child").mkdir(parents=True)
    (outside / "child").chmod(0o500)
    (root / "link").symlink_to(outside)
    try:
        assert git_guard._make_removable(str(root), str(root / "gone" / "child")) is None
        assert git_guard._make_removable(str(root), str(root / "link" / "child")) is None

        assert stat.S_IMODE((outside / "child").stat().st_mode) == 0o500
    finally:
        (outside / "child").chmod(0o755)


@needs_permissions
def test_cleanup_never_loosens_the_directory_the_sandbox_is_in(tmp_path, sandboxes):
    """The caller's directory is not the sandbox's to change: made
    read-only, it keeps the clone's root in place, and cleanup says so
    rather than chmod its way out."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    sandboxes.chmod(0o555)
    try:
        with pytest.raises(GitGuardError, match="could not be removed"):
            sandbox.cleanup()

        assert stat.S_IMODE(sandboxes.stat().st_mode) == 0o555
    finally:
        sandboxes.chmod(0o755)
        sandbox.cleanup()


def test_a_clone_cleanup_cannot_remove_is_an_error_that_never_masks_another(
        tmp_path, sandboxes, monkeypatch):
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    sandbox = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    monkeypatch.setattr(git_guard.shutil, "rmtree", lambda *args, **kwargs: None)

    with pytest.raises(GitGuardError, match="could not be removed"):
        sandbox.cleanup()
    with pytest.warns(RuntimeWarning, match="could not be removed"), \
            pytest.raises(KeyError, match="the runner failed"), sandbox:
        raise KeyError("the runner failed")

    monkeypatch.undo()
    sandbox.cleanup()
    assert list(sandboxes.iterdir()) == []


@needs_permissions
def test_a_parent_that_is_missing_or_unwritable_is_a_git_guard_error(tmp_path, sandboxes):
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})

    with pytest.raises(GitGuardError, match="cannot make a sandbox"):
        prepare_sandbox(repo, "HEAD", parent=tmp_path / "missing")
    sandboxes.chmod(0o555)
    try:
        with pytest.raises(GitGuardError, match="cannot make a sandbox"):
            prepare_sandbox(repo, "HEAD", parent=sandboxes)
    finally:
        sandboxes.chmod(0o755)


def test_the_checkout_is_bounded_by_the_clone_timeout(tmp_path, sandboxes, monkeypatch):
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    timeouts = {}
    real = git_guard.git

    def spy(repo, *args, **kwargs):
        timeouts.setdefault(args[0], kwargs.get("timeout"))
        return real(repo, *args, **kwargs)

    monkeypatch.setattr(git_guard, "git", spy)
    prepare_sandbox(repo, "HEAD", parent=sandboxes, timeout=77).cleanup()

    assert timeouts["clone"] == timeouts["checkout"] == 77


@needs_permissions
def test_a_patch_that_cannot_carry_every_path_asked_for_is_refused(tmp_path, sandboxes):
    """git add skips a FIFO and a file it cannot read without failing; the
    patch is checked against the paths asked for, not trusted."""
    repo = git_repo(tmp_path, {"m.py": "x = 1\n"})
    with prepare_sandbox(repo, "HEAD", parent=sandboxes) as sandbox:
        (sandbox.path / "m.py").write_text("x = 2\n", encoding="utf-8")
        os.mkfifo(str(sandbox.path / "pipe"))
        with pytest.raises(GitGuardError, match="pipe"):
            sandbox.patch(("m.py", "pipe"))
        locked = sandbox.path / "locked"
        locked.mkdir()
        (locked / "f.py").write_text("x\n", encoding="utf-8")
        locked.chmod(0)
        try:
            with pytest.raises(GitGuardError, match=r"locked/f\.py"):
                sandbox.patch(("m.py", "locked/f.py"))
        finally:
            locked.chmod(0o755)


def test_a_patch_refuses_an_nfd_spelling_of_a_non_ascii_path(tmp_path, sandboxes):
    """Deliberate: the verdict's paths are NFC (fix_scope), as git reports
    them, so an NFD spelling is not quietly taken to mean the same file."""
    nfc = unicodedata.normalize("NFC", "café.py")
    repo = git_repo(tmp_path, {nfc: "x = 1\n"})
    with prepare_sandbox(repo, "HEAD", parent=sandboxes) as sandbox:
        (sandbox.path / nfc).write_text("x = 2\n", encoding="utf-8")
        assert sandbox.patch((nfc,))

        with pytest.raises(GitGuardError):
            sandbox.patch((unicodedata.normalize("NFD", nfc),))


# --- the snapshot ------------------------------------------------------------------------

@pytest.fixture
def sandbox(tmp_path, sandboxes):
    repo = git_repo(tmp_path, {"m.py": "x = 1\n", "sub/n.py": "y = 1\n"})
    made = prepare_sandbox(repo, "HEAD", parent=sandboxes)
    yield made
    made.cleanup()


@pytest.mark.parametrize("label,change", [
    (".git/config", lambda g: g.joinpath("config").write_text(
        g.joinpath("config").read_text() + "[core]\n\tfsmonitor = /bin/true\n")),
    (".git/hooks/pre-commit", lambda g: (g.joinpath("hooks").mkdir(),
                                         g.joinpath("hooks", "pre-commit").write_text("x"))),
    (".git/info/attributes", lambda g: (g.joinpath("info").mkdir(),
                                        g.joinpath("info", "attributes").write_text("* diff"))),
    (".git/HEAD", lambda g: g.joinpath("HEAD").write_text("ref: refs/heads/main\n")),
    (".git/index", lambda g: g.joinpath("index").write_bytes(b"")),
    (".git/packed-refs", lambda g: g.joinpath("packed-refs").write_text("\n")),
])
def test_every_change_to_the_sandboxs_git_files_is_reported(sandbox, label, change):
    """`.git` is invisible to `git diff`, so it is compared file by file with
    the snapshot, by reading files: no git command runs to find out."""
    state = snapshot_git_state(sandbox)
    change(sandbox.path / ".git")

    found = verify_git_state(state)

    assert [c.label for c in found] == [label]
    assert found[0].change in ("added", "changed")


def test_a_gitattributes_anywhere_in_the_tree_is_held_to_the_snapshot(sandbox):
    state = snapshot_git_state(sandbox)
    (sandbox.path / "sub" / ".gitattributes").write_text("* filter=x\n", encoding="utf-8")

    found = verify_git_state(state)

    assert [(c.label, c.change) for c in found] == [("sub/.gitattributes", "added")]
    assert "filter" in found[0].reason


@pytest.mark.parametrize("label", [
    "sub/.GIT/HEAD", "sub/.Git", "sub/.g\u200cit/HEAD", "sub/.\ufeffgit",
    "src/.GitAttributes", "src/.gitattribute\u200cs", "src/.GITATTRIBUTES\u206a"])
def test_a_git_name_in_any_spelling_a_file_system_may_match_is_refused(sandbox, label):
    """`.GIT` is `.git` on a case-insensitive file system, and HFS+ also
    ignores some code points (`.g\u200cit`). verify_git_state refuses every
    such spelling on any file system, so these run, and must hold, here."""
    state = snapshot_git_state(sandbox)
    target = sandbox.path / label
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("* filter=x\n", encoding="utf-8")

    found = verify_git_state(state)

    assert [(c.label, c.change) for c in found] == [(label, "added")]


@pytest.mark.parametrize("label", ["sub/a.git/HEAD", "sub/.gitx", "src/x.gitattributes",
                                   "src/.gitattributes.bak", "sub/\u200c.gi"])
def test_a_name_that_only_resembles_a_git_name_is_not_refused(sandbox, label):
    state = snapshot_git_state(sandbox)
    target = sandbox.path / label
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x\n", encoding="utf-8")

    assert verify_git_state(state) == ()


#: git's own list of the code points HFS+ ignores in names (utf8.c,
#: next_hfs_char), written out here rather than read from git_guard, and
#: its neighbours, which HFS+ does not ignore.
HFS_IGNORED = (0x200C, 0x200D, 0x200E, 0x200F, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
               0x206A, 0x206B, 0x206C, 0x206D, 0x206E, 0x206F, 0xFEFF)
HFS_KEPT = (0x200B, 0x2010, 0x2029, 0x202F, 0x2069, 0x2070, 0xFEFE)


def git_refuses_as_dotgit(repo, name):
    """Whether git itself (core.protectHFS) refuses `sub/<name>/x` as a `.git`."""
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"x\n",
                          capture_output=True, check=True, timeout=60).stdout.decode().strip()
    added = subprocess.run(
        ["git", "-c", "core.protectHFS=true", "update-index", "--add", "--cacheinfo",
         f"100644,{blob},sub/{name}/x"], cwd=repo, capture_output=True, timeout=60)
    return added.returncode != 0


@pytest.mark.parametrize("point", HFS_IGNORED + HFS_KEPT, ids=lambda point: f"U+{point:04X}")
def test_an_hfs_ignored_code_point_is_refused_exactly_where_git_refuses_it(sandbox, point):
    """`.g<point>it` is `.git` on HFS+ when HFS+ ignores `point`. git's own
    core.protectHFS is the oracle: verify_git_state refuses the name exactly
    when git does, so the list cannot drift from git's."""
    name = f".g{chr(point)}it"
    oracle = git_refuses_as_dotgit(sandbox.path, name)
    assert oracle == (point in HFS_IGNORED), "the list above is git's"
    run(sandbox.path, "rm", "--cached", "--quiet", "--ignore-unmatch", "-r", "sub")
    state = snapshot_git_state(sandbox)
    target = sandbox.path / "sub" / name / "HEAD"
    target.parent.mkdir(parents=True)
    target.write_text("ref: refs/heads/main\n", encoding="utf-8")

    refused = [c.label for c in verify_git_state(state)]

    assert refused == ([f"sub/{name}/HEAD"] if oracle else [])


def test_an_unchanged_sandbox_reports_nothing(sandbox):
    state = snapshot_git_state(sandbox)
    git(sandbox.path, "diff", "HEAD")

    assert verify_git_state(state) == () and tree_changes(state) == ()


def test_the_manifest_sees_every_file_git_would_not(sandbox):
    """Ignored, nested-ignored and plain edits alike: the work tree is read
    as files, outside git's opinion of what counts."""
    (sandbox.path / ".gitignore").write_text("build/\n", encoding="utf-8")
    state = snapshot_git_state(sandbox)
    (sandbox.path / "build").mkdir()
    (sandbox.path / "build" / "out.py").write_text("x\n", encoding="utf-8")
    (sandbox.path / "sub" / "hidden").mkdir()
    (sandbox.path / "sub" / "hidden" / ".gitignore").write_text("*\n", encoding="utf-8")
    (sandbox.path / "sub" / "hidden" / "new.py").write_text("x\n", encoding="utf-8")
    (sandbox.path / "m.py").write_text("x = 2\n", encoding="utf-8")
    (sandbox.path / "sub" / "n.py").unlink()

    assert tree_changes(state) == ("build/out.py", "m.py", "sub/hidden/.gitignore",
                                   "sub/hidden/new.py", "sub/n.py")


def test_a_snapshot_needs_a_sandbox_with_a_real_git_directory(sandbox, tmp_path):
    with pytest.raises(GitGuardError, match="sandbox"):
        snapshot_git_state(tmp_path)
    real = sandbox.path / ".git"
    moved = tmp_path / "moved-git"
    real.rename(moved)
    real.symlink_to(moved)

    with pytest.raises(GitGuardError, match="git directory"):
        snapshot_git_state(sandbox)


@pytest.mark.parametrize("where", [".git/config", ".git"])
def test_a_nested_git_directory_or_file_is_refused_before_git_runs(sandbox, where):
    """A `.git` below the top (a directory with a config, or a `gitdir:`
    file) makes git treat that directory as a repository of its own, and a
    git that descends into it reads that repository's config: code the
    review's git would run."""
    state = snapshot_git_state(sandbox)
    target = sandbox.path / "sub" / where
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("[core]\n\tfsmonitor = touch /tmp/never\n" if where.endswith("config")
                      else "gitdir: /elsewhere\n", encoding="utf-8")

    found = verify_git_state(state)

    assert [c.label for c in found] == [f"sub/{where}"]
    assert "nested git" in found[0].reason


@needs_permissions
def test_a_directory_the_agent_makes_unreadable_is_a_change(sandbox):
    """os.walk skips a directory it cannot list unless told otherwise; one the
    agent locked is recorded, so what it hides shows as a change."""
    state = snapshot_git_state(sandbox)
    hidden = sandbox.path / "hidden"
    hidden.mkdir()
    (hidden / "new.py").write_text("x = 1\n", encoding="utf-8")
    hidden.chmod(0)
    try:
        assert tree_changes(state) == ("hidden",)
    finally:
        hidden.chmod(0o755)
