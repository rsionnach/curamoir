"""Synthetic replay-corpus entries for the corpus, bundle and replay tests.

Built from scratch, never trimmed from a real record (the publication rule:
a corpus entry holds public repository content and reviewer findings only).
"""

from __future__ import annotations

import json
from pathlib import Path

BLANK_SHA = "0" * 40


def finding(lens: str, severity: str = "IMPORTANT", claim: str = "a claim",
            path: str | None = "src/a.py", start: int | None = 1, end: int | None = 2) -> dict:
    return {"lens": lens, "severity": severity, "path": path, "start_line": start,
            "end_line": end, "claim": claim, "evidence": "seen", "fix": None,
            "fingerprint": None, "status": None}


def write_entry(root: Path, name: str, *, rounds: list | None = None,
                fidelity: str = "recorded", diff: bytes = b"diff --git a/x b/x\n",
                brief: bytes | None = b"the brief\n", escape: bool = False,
                meta_extra: dict | None = None) -> Path:
    """One entry directory with the four files; ``rounds`` is recorded.json's."""
    entry = root / name
    entry.mkdir(parents=True)
    meta = {
        "schema_version": 1, "entry": name, "bead": name, "record": name,
        "repo": "demo", "part": None, "base": BLANK_SHA, "head": BLANK_SHA,
        "synthetic_base": BLANK_SHA, "synthetic_head": BLANK_SHA,
        "base_tree": BLANK_SHA, "tree_sha": BLANK_SHA, "unavailable": None,
        "bundle": {"repo": "demo", "sha256": "0" * 64},
        "fidelity": fidelity, "blocking_findings": 0, "escape": escape,
    }
    meta.update(meta_extra or {})
    recorded = {"schema_version": 1, "entry": name, "fidelity": fidelity,
                "rounds": rounds if rounds is not None else [],
                "cross_repo_findings": [], "escaped": None}
    (entry / "meta.json").write_text(json.dumps(meta))
    (entry / "recorded.json").write_text(json.dumps(recorded))
    (entry / "diff.patch").write_bytes(diff)
    if brief is not None:
        (entry / "brief.md").write_bytes(brief)
    return entry


def first_round(lens: str, *severities: str, iteration: int = 1) -> dict:
    return {"lens": lens, "iteration": iteration, "recorded_iteration": None,
            "findings": [finding(lens, s, claim=f"claim {i}") for i, s in enumerate(severities)]}


_GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def _git(repo: Path, *args: str) -> str:
    import os
    import subprocess
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(_GIT_ENV)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def make_bundle(tmp: Path, name: str = "demo") -> dict:
    """A two-commit repository bundled whole: the bundle's path, the base and
    head commits and their trees, and the bundle's sha256 and size."""
    import hashlib
    src = tmp / f"{name}-src"
    src.mkdir(parents=True)
    _git(src, "init", "-q", "-b", "main")
    (src / "a.py").write_text("def f():\n    return 1\n")
    _git(src, "add", "a.py")
    _git(src, "commit", "-q", "-m", "base")
    base = _git(src, "rev-parse", "HEAD")
    (src / "a.py").write_text("def f():\n    return 2\n")
    (src / "b.py").write_text("X = 1\n")
    _git(src, "add", "a.py", "b.py")
    _git(src, "commit", "-q", "-m", "head")
    head = _git(src, "rev-parse", "HEAD")
    path = tmp / f"{name}.bundle"
    _git(src, "bundle", "create", str(path), "--all")
    data = path.read_bytes()
    return {"path": path, "base": base, "head": head,
            "base_tree": _git(src, "rev-parse", f"{base}^{{tree}}"),
            "tree_sha": _git(src, "rev-parse", f"{head}^{{tree}}"),
            "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "data": data,
            "repo": name}


def bundle_meta(made: dict) -> dict:
    """``write_entry``'s ``meta_extra`` for an entry at ``make_bundle``'s commits."""
    return {"repo": made["repo"], "synthetic_base": made["base"],
            "synthetic_head": made["head"], "base_tree": made["base_tree"],
            "tree_sha": made["tree_sha"],
            "bundle": {"repo": made["repo"], "sha256": made["sha256"]}}
