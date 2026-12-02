"""cm-2qp.10: `uvx --from git+https://github.com/rsionnach/curamoir curamoir`
works in a fresh VM.

What uvx does with that is: build this project's wheel, install it with its
dependencies (PyYAML) into a venv of its own, and run the `curamoir` console
script. These tests do the same without the network: build the wheel from
this checkout (`uv build --offline`), install it into a fresh `uv venv`
(PyYAML from the local uv cache), and run everything from a temporary
working directory with no PYTHONPATH, so the source tree is not reachable:
`curamoir.__file__` must be in the venv. Then: the console scripts run;
the packaged hooks.json and templates are found (`curamoir init` scaffolds
the templates byte for byte, and writes the workflow); `curamoir run brief`
runs; the work list runs the lint as its own process (the `curamoir-lint`
console script); and the denylist --settings the installed package writes
for the fix step name a command that exists and denies `rm -rf build`, run
through a shell as Claude Code runs a command hook (tests/test_job_env.py
does the same from the checkout).

Skipped, with the reason, only when uv is absent or a probe finds the
offline cache lacks the known-good inputs (KNOWN_GOOD: the build backend
and PyYAML, installed into a scratch venv of their own): no install is no
evidence either way. WHY a probe and not uv's error text: offline, uv
hints "the network was disabled" for ANY resolution failure, a misspelt
dependency included. Once the probe has installed them, any build or
install failure (a force-include of a path that is gone, a dependency that
cannot be resolved) is a broken package and fails.

With CURAMOIR_REQUIRE_PACKAGING set nothing skips: a missing uv or a cache
lacking KNOWN_GOOD fails (_unavailable). cúramóir's own CI sets it
(cm-iokd), which is what makes the skip elsewhere acceptable: these tests
are enforced there. WHY not `CI`: the local OS sandbox sets CI for every
test run it wraps, and inside it uv and its cache (under the user's home)
cannot be reached by design, so `CI` does not say the tools are meant to
be present (cm-afyh).
"""

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
from tests.repo_root import REPO_ROOT as ROOT

#: What building and installing the wheel needs from the uv cache, written
#: here rather than read from pyproject.toml: the build backend
#: ([build-system] requires) and the one runtime dependency. Read from
#: pyproject.toml, a dependency that cannot be resolved would fail the probe
#: and skip, the very failure this module is to catch.
KNOWN_GOOD = ("hatchling", "pyyaml>=6")


#: Set (to anything non-empty) where these tests must run: module docstring.
REQUIRE = "CURAMOIR_REQUIRE_PACKAGING"


def _unavailable(reason):
    """The wheel cannot be built or installed here for `reason`: a failure
    where REQUIRE is set, a skip with the reason anywhere else."""
    if os.environ.get(REQUIRE):
        pytest.fail(f"{reason} (and {REQUIRE} is set, so this may not skip)")
    pytest.skip(reason)


def _skip_unless_cached(step, base):
    """_unavailable when the offline cache cannot install KNOWN_GOOD into a
    scratch venv; return otherwise, so that any later failure fails."""
    probe = base / "probe"
    made = step("venv", "--offline", "--quiet", str(probe))
    if made.returncode != 0:
        _unavailable("uv cannot make a venv here (a cache it cannot write to, say), so "
                     f"nothing can be built or installed: {made.stderr[-2000:]}")
    probed = step("pip", "install", "--offline", "--quiet", "--python",
                  str(probe / "bin" / "python"), *KNOWN_GOOD)
    if probed.returncode != 0:
        _unavailable(f"the uv cache lacks {KNOWN_GOOD}, so nothing can be built or "
                     f"installed offline: {probed.stderr[-2000:]}")


@pytest.mark.parametrize("ci", ["true", None], ids=["CI-set", "CI-unset"])
def test_a_missing_tool_skips_unless_packaging_is_required(monkeypatch, ci):
    """Whatever `CI` says (the OS sandbox sets it for every run it wraps),
    a missing tool skips with its reason; only REQUIRE turns that into a
    failure, which names the variable."""
    monkeypatch.delenv("CI", raising=False)
    if ci:
        monkeypatch.setenv("CI", ci)
    monkeypatch.delenv(REQUIRE, raising=False)
    with pytest.raises(pytest.skip.Exception, match="uv is not installed"):
        _unavailable("uv is not installed")

    monkeypatch.setenv(REQUIRE, "1")
    _fails_naming_require(lambda: _unavailable("uv is not installed"), "uv is not installed")


@pytest.mark.parametrize("failing", ["venv", "pip"])
def test_a_uv_that_cannot_make_the_probe_goes_the_same_way(tmp_path, monkeypatch, failing):
    """uv present but unable to make the probe venv (a cache it cannot
    initialise) or to install KNOWN_GOOD into it: a skip with uv's own
    words, and a failure only where REQUIRE is set."""
    def step(*argv):
        code = 2 if argv[0] == failing else 0
        return subprocess.CompletedProcess(argv, code, "", "error: uv said why")

    monkeypatch.delenv(REQUIRE, raising=False)
    with pytest.raises(pytest.skip.Exception, match="uv said why"):
        _skip_unless_cached(step, tmp_path)

    monkeypatch.setenv(REQUIRE, "1")
    _fails_naming_require(lambda: _skip_unless_cached(step, tmp_path), "uv said why")


def test_the_fixture_skips_on_a_missing_uv_through_unavailable(monkeypatch):
    """The fixture's own lookup (_uv), not only _unavailable: no uv on PATH
    skips where REQUIRE is not set."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.delenv(REQUIRE, raising=False)
    with pytest.raises(pytest.skip.Exception, match="uv is not installed"):
        _uv()


def test_the_fixture_fails_on_a_missing_uv_where_required(monkeypatch):
    """The same lookup fails, naming REQUIRE, where it is set."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setenv(REQUIRE, "1")
    _fails_naming_require(_uv, "uv is not installed")


def _fails_naming_require(call, reason):
    """`call` fails (not skips) with `reason` and the variable's name. WHY
    both outcomes are caught: pytest.raises(pytest.fail.Exception) lets a
    skip through, which would turn this check into a skipped test."""
    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception)) as outcome:
        call()
    assert outcome.type is pytest.fail.Exception, outcome.value
    assert reason in str(outcome.value) and REQUIRE in str(outcome.value)


def _clean_environment():
    """The test's environment without anything that points Python or uv at
    this checkout or its dev venv."""
    environment = {name: value for name, value in os.environ.items()
                   if not name.startswith(("PYTHON", "VIRTUAL_ENV", "UV_", "CURAMOIR_"))}
    environment["PYTHONIOENCODING"] = "utf-8"
    return environment


def _uv():
    """uv's path, or _unavailable."""
    uv = shutil.which("uv")
    if uv is None:
        _unavailable("uv is not installed, so the wheel cannot be built and installed")
    return uv


@pytest.fixture(scope="module")
def installed_venv(tmp_path_factory):
    """(bin directory, working directory) of a fresh venv with the wheel
    built from this checkout installed in it."""
    uv = _uv()
    base = tmp_path_factory.mktemp("installed")
    environment = _clean_environment()

    def step(*argv):
        return subprocess.run([uv, *argv], capture_output=True, text=True, env=environment,
                              cwd=base, timeout=300)

    _skip_unless_cached(step, base)
    built = step("build", "--wheel", "--offline", "--out-dir", str(base / "dist"), str(ROOT))
    assert built.returncode == 0, f"building the wheel failed: {built.stderr[-2000:]}"
    (wheel,) = (base / "dist").glob("curamoir-*.whl")
    venv = base / "venv"
    made = step("venv", "--offline", "--quiet", str(venv))
    assert made.returncode == 0, made.stderr
    added = step("pip", "install", "--offline", "--quiet", "--python",
                 str(venv / "bin" / "python"), str(wheel))
    assert added.returncode == 0, f"installing the wheel and PyYAML failed: {added.stderr[-2000:]}"
    work = base / "work"
    work.mkdir()
    return venv / "bin", work


def run(installed_venv, *argv, cwd=None, **kwargs):
    bin_directory, work = installed_venv
    return subprocess.run([str(bin_directory / argv[0]), *argv[1:]], capture_output=True,
                          text=True, env=_clean_environment(), cwd=cwd or work, timeout=120,
                          **kwargs)


def python(installed_venv, code):
    """Run `code` in the installed interpreter, isolated (-I), from the work
    directory; its stdout parsed as JSON."""
    ran = run(installed_venv, "python", "-I", "-c", code)
    assert ran.returncode == 0, ran.stderr
    return json.loads(ran.stdout)


@pytest.fixture
def repo(installed_venv, tmp_path):
    """A fresh git repository, initialised by the installed `curamoir init`."""
    path = tmp_path / "repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "app.py").write_text("x = 1\n", encoding="utf-8")
    ran = run(installed_venv, "curamoir", "init", "--repo", str(path), "--github-workflow")
    assert ran.returncode == 0, ran.stdout + ran.stderr
    return path


def test_the_console_scripts_run_with_no_source_tree(installed_venv):
    for script in ("curamoir", "curamoir-lint"):
        ran = run(installed_venv, script, "--help")
        assert ran.returncode == 0, ran.stderr
        assert "usage:" in ran.stdout


def test_curamoir_is_imported_from_the_venv_and_reads_its_packaged_files(installed_venv):
    bin_directory, _work = installed_venv
    venv = bin_directory.parent.resolve()
    seen = python(installed_venv, (
        "import json, curamoir, curamoir.plugin_files as p, curamoir.sweep as s,"
        " curamoir.fix_step as f;"
        "print(json.dumps({'file': curamoir.__file__, 'installed': p.INSTALLED,"
        " 'root': str(p.ROOT), 'hooks': p.HOOKS_JSON.is_file(),"
        " 'templates': sorted(x.name for x in p.TEMPLATES.iterdir()),"
        " 'examples': sorted(x.name for x in p.PYTHON_EXAMPLES.iterdir()),"
        " 'lenses': {x.name: x.read_bytes().hex() for x in p.LENSES.iterdir()},"
        " 'lint': str(s.LINT), 'plugin_root': str(f.PLUGIN_ROOT)}))"))

    assert Path(seen["file"]).resolve().is_relative_to(venv)
    assert not Path(seen["file"]).resolve().is_relative_to(ROOT)
    assert seen["installed"] is True
    assert Path(seen["root"]).is_relative_to(venv) and seen["plugin_root"] == seen["root"]
    assert seen["hooks"]
    assert seen["templates"] == sorted(p.name for p in (ROOT / "templates").iterdir())
    # The test guard rules round 0 runs (cm-8ap.15) are in the wheel.
    assert seen["examples"] == sorted(p.name for p in (ROOT / "examples" / "python").iterdir())
    # The round-1 lens files (cm-8ap.29) are in the wheel, byte for byte.
    assert seen["lenses"] == {p.name: p.read_bytes().hex() for p in (ROOT / "lenses").iterdir()}
    assert len(seen["lenses"]) == 4
    assert Path(seen["lint"]).resolve() == (bin_directory / "curamoir-lint").resolve()


def test_init_scaffolds_the_packaged_templates(repo):
    """Byte for byte the checkout's templates: the packaged copy is found,
    not scaffold's built-in fallback text."""
    assert ((repo / ".curamoir" / "principles.md").read_bytes()
            == (ROOT / "templates" / "principles.md").read_bytes())
    assert ((repo / ".github" / "workflows" / "curamoir-sweep.yml").read_bytes()
            == (ROOT / "templates" / "github" / "curamoir-sweep.yml").read_bytes())


def test_run_brief_runs(installed_venv, repo):
    ran = run(installed_venv, "curamoir", "run", "brief", "--repo", str(repo))

    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "ran 'brief': success" in ran.stdout
    assert (repo / ".curamoir" / "briefs" / "latest.md").is_file()


def test_doctor_says_the_hooks_belong_to_the_plugin_not_that_they_are_missing(
        installed_venv, repo):
    seen = python(installed_venv, (
        "import json; from curamoir.doctor import _check_hooks;"
        f"print(json.dumps([[f.level, f.detail] for f in _check_hooks({str(repo)!r})]))"))
    ran = run(installed_venv, "curamoir", "doctor", "--repo", str(repo))

    assert seen == [["ok", "not probed: this cúramóir is an installed package, and the "
                           "hooks are registered by the Claude Code plugin, not by it"]]
    assert "Reinstall the plugin" not in ran.stdout
    assert "the hooks are registered by the Claude Code plugin" in " ".join(ran.stdout.split())


def test_the_work_list_runs_the_lint_as_its_own_process(installed_venv, repo):
    """sweep.work_list starts sweep.LINT; installed, that is the
    `curamoir-lint` console script. A report it could not get would be a
    LintUntrusted, exit 2."""
    ran = run(installed_venv, "curamoir", "sweep-work-list", "--repo", str(repo))

    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert json.loads(ran.stdout)["outcome"] == "no_work"


def test_the_installed_denylist_settings_deny_rm_rf_inside_a_job(installed_venv, repo):
    """The fix step's --settings from the installed package, each PreToolUse
    command run through /bin/sh with the repository as its working
    directory and CURAMOIR_JOB set, as the fix step's `claude` would: the
    command names the venv's interpreter (it exists, and is not the
    checkout's launcher), and it denies."""
    bin_directory, _work = installed_venv
    settings = python(installed_venv, "import json, curamoir.fix_step as f; "
                                      "print(json.dumps(f.pretooluse_settings()))")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
               "tool_input": {"command": "rm -rf build/"}, "cwd": str(repo)}

    (entry,) = settings["hooks"]["PreToolUse"]
    assert set(settings["hooks"]) == {"PreToolUse"} and entry["matcher"] == "Bash"
    (hook,) = entry["hooks"]
    argv = shlex.split(hook["command"])
    assert argv[1:] == ["-I", "-m", "curamoir.hooks.pretooluse"]
    assert Path(argv[0]).is_file() and Path(argv[0]).parent == bin_directory
    assert str(ROOT) not in hook["command"]
    environment = dict(_clean_environment(), CURAMOIR_JOB="sweep", CURAMOIR_USE_DCG="0")
    ran = subprocess.run(["/bin/sh", "-c", hook["command"]], input=json.dumps(payload),
                         capture_output=True, text=True, cwd=repo, env=environment,
                         timeout=hook["timeout"])

    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.strip(), "the installed hook allowed rm -rf: " + ran.stderr
    assert json.loads(ran.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
