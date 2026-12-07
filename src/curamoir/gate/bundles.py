"""The replay corpus's bundles: fetch, verify, cache and check out
(cm-8ap.12; spec v1.21 §11 "Replay corpus", E5-R26).

A corpus entry holds its change as ``diff.patch``, not the repository. The
repository comes from a per-repo git bundle published as a release asset and
listed in ``fixtures/r5-replay/bundles.json`` with its URL, size and sha256.
The harness reads nothing from the source repository's git content.

**Fetch.** A bundle is downloaded once into the user's cache
(``$XDG_CACHE_HOME/curamoir/corpus/<release_tag>/<repo>.bundle``, else
``~/.cache/...``). A cached file is used only after its size and sha256 verify
on that use: a file truncated or changed since an earlier verified fetch is
deleted and fetched again. A download streams into a temporary file beside
the final one, hashing as it goes, and is stopped at ``size + 1`` bytes, so a
response longer than ``bundles.json`` says (or one that never ends) cannot
fill the disk. A size or sha256 mismatch removes the temporary file; only a
verified file is moved into place (``os.replace``).

**Import and verify.** The bundle is fetched into a fresh repository with
git_guard's hardened git (``import_bundle``), once per repository. Before an
entry is reviewed, its synthetic base and head must exist there and their
trees must equal the recorded ``base_tree`` and ``tree_sha``, since the tree is
what the recorded gate reviewed (``verify_entry``); a failure is a BundleError
naming the entry. The reviewers' checkout is then a git_guard sandbox cloned
from that repository at the synthetic head (gate/replay.py), the same kind
of clone the gate reviews in.
"""

from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
import re
import tempfile
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from curamoir.gate.corpus import BUNDLES_FILE, Entry
from curamoir.git_guard import GitGuardError, git

OPEN_TIMEOUT = 60
#: The whole download's bound: OPEN_TIMEOUT bounds each socket wait only, so
#: a server that trickles a few bytes a minute would otherwise never end.
DOWNLOAD_DEADLINE = 1800
#: The clock the deadline reads (the tests' seam).
_clock = time.monotonic
CHUNK = 1024 * 1024
#: A bundle import or checkout of a large repository takes longer than the
#: default git bound.
GIT_TIMEOUT = 600

_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
#: A repo or release tag names a cache path component.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_FIELDS = ("repo", "url", "sha256", "size", "release_tag")


class BundleError(Exception):
    """A bundle that cannot be fetched, verified or checked out."""


@dataclass(frozen=True)
class Bundle:
    repo: str
    url: str
    sha256: str
    size: int
    release_tag: str


def _bundle(raw: Any, n: int) -> Bundle:
    if not isinstance(raw, dict):
        raise BundleError(f"{BUNDLES_FILE}: bundle {n} must be an object")
    label = raw.get("repo") if isinstance(raw.get("repo"), str) else f"bundle {n}"
    for key in _FIELDS:
        if key not in raw:
            raise BundleError(f"{BUNDLES_FILE}: {label}: {key} is missing")
    repo, url, sha256, size, tag = (raw[k] for k in _FIELDS)
    for key, value in (("repo", repo), ("release_tag", tag)):
        if not (isinstance(value, str) and _NAME.fullmatch(value) and ".." not in value):
            raise BundleError(f"{BUNDLES_FILE}: {label}: {key} {value!r} is not a plain name")
    if not (isinstance(url, str) and url.startswith("https://")):
        raise BundleError(f"{BUNDLES_FILE}: {label}: url must be https")
    if not (isinstance(sha256, str) and _SHA256.fullmatch(sha256)):
        raise BundleError(f"{BUNDLES_FILE}: {label}: sha256 must be 64 lower-case hex digits")
    if not (isinstance(size, int) and not isinstance(size, bool) and size > 0):
        raise BundleError(f"{BUNDLES_FILE}: {label}: size must be a positive integer")
    return Bundle(repo=repo, url=url, sha256=sha256, size=size, release_tag=tag)


def load_bundles(root: Path) -> dict[str, Bundle]:
    """``bundles.json`` under the corpus root, repo -> Bundle."""
    path = Path(root) / BUNDLES_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as err:
        raise BundleError(f"{BUNDLES_FILE}: cannot be read: {err}") from err
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise BundleError(f"{BUNDLES_FILE}: schema_version must be 1")
    if not isinstance(data.get("bundles"), list):
        raise BundleError(f"{BUNDLES_FILE}: bundles must be a list")
    out: dict[str, Bundle] = {}
    for n, raw in enumerate(data["bundles"], 1):
        bundle = _bundle(raw, n)
        if bundle.repo in out:
            raise BundleError(f"{BUNDLES_FILE}: {bundle.repo} is listed twice")
        out[bundle.repo] = bundle
    return out


def cache_dir(environ: Mapping[str, str] = os.environ) -> Path:
    base = environ.get("XDG_CACHE_HOME")
    if base:
        return Path(base) / "curamoir" / "corpus"
    home = environ.get("HOME")
    return (Path(home) if home else Path.home()) / ".cache" / "curamoir" / "corpus"


def _verified(path: Path, bundle: Bundle) -> bool:
    """True when ``path`` has the bundle's size and sha256."""
    try:
        if path.stat().st_size != bundle.size:
            return False
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(CHUNK), b""):
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest() == bundle.sha256


def _download(bundle: Bundle, dest: Path, opener: Callable) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{bundle.repo}.", suffix=".part")
    tmp = Path(tmp_name)
    try:
        digest, total, limit = hashlib.sha256(), 0, bundle.size + 1
        started = _clock()
        with os.fdopen(fd, "wb") as out:
            try:
                with opener(bundle.url, timeout=OPEN_TIMEOUT) as response:
                    # read1 returns what one socket wait gave, so the
                    # deadline is checked after every wait; read(n) would
                    # block until n bytes came, however slowly.
                    read = getattr(response, "read1", response.read)
                    while total < limit:
                        if _clock() - started > DOWNLOAD_DEADLINE:
                            raise BundleError(f"{bundle.repo}: download from {bundle.url} "
                                              f"passed its {DOWNLOAD_DEADLINE} s deadline")
                        chunk = read(min(CHUNK, limit - total))
                        if not chunk:
                            break
                        total += len(chunk)
                        digest.update(chunk)
                        out.write(chunk)
            except (OSError, ValueError, http.client.HTTPException) as err:
                # HTTPException: a body cut short (IncompleteRead) is not an OSError.
                raise BundleError(f"{bundle.repo}: download from {bundle.url} failed: "
                                  f"{err}") from err
        if total != bundle.size:
            more = "more than" if total > bundle.size else f"{total} bytes, not"
            raise BundleError(f"{bundle.repo}: download gave {more} the {bundle.size} bytes "
                              f"{BUNDLES_FILE} records (size)")
        if digest.hexdigest() != bundle.sha256:
            raise BundleError(f"{bundle.repo}: download's sha256 {digest.hexdigest()} is not "
                              f"the recorded {bundle.sha256}")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def fetch(bundle: Bundle, cache: Path, *, opener: Callable = urllib.request.urlopen) -> Path:
    """The bundle's verified file in ``cache``, downloaded if absent or bad.

    The cache is the user's, shared by every repository and run, so the
    check, the download and the replace are done under an exclusive flock
    on ``<cache>/<release_tag>/.<repo>.lock``: two runs never download the
    same bundle at once, and one never removes a file the other has just
    verified. The kernel drops the lock when its holder dies. Under it, a
    partial download a killed run left behind (``.<repo>.*.part``) is
    removed."""
    dest = Path(cache) / bundle.release_tag / f"{bundle.repo}.bundle"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest.parent / f".{bundle.repo}.lock", "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if dest.exists() or dest.is_symlink():
            if not dest.is_symlink() and dest.is_file() and _verified(dest, bundle):
                return dest
            dest.unlink(missing_ok=True)
        # Exactly this repo's: mkstemp's random part has no dot, so repo
        # "a" never matches repo "a.b"'s ".a.b.<random>.part".
        own = re.compile(rf"\.{re.escape(bundle.repo)}\.[a-z0-9_]+\.part")
        for stale in dest.parent.iterdir():
            if own.fullmatch(stale.name):
                stale.unlink(missing_ok=True)
        _download(bundle, dest, opener)
    return dest


def _sha(entry: Entry, key: str) -> str:
    value = entry.meta.get(key)
    if not (isinstance(value, str) and _SHA.fullmatch(value)):
        raise BundleError(f"{entry.name}: {key} {value!r} is not a commit or tree id")
    return value


def import_bundle(bundle_path: Path, dest: Path) -> None:
    """A fresh repository at ``dest`` holding every ref of the bundle as a
    branch under ``corpus/`` (``refs/heads/corpus/...``), so a clone of it
    (git_guard.prepare_sandbox, the reviewers' checkout) carries every
    commit. GitGuardError on failure."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    git(dest, "init", "-q")
    git(dest, "fetch", "-q", "--end-of-options", str(Path(bundle_path).resolve()),
        "refs/*:refs/heads/corpus/*", timeout=GIT_TIMEOUT)


def _tree(repo: Path, commit: str) -> str | None:
    out = git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options",
              f"{commit}^{{tree}}", ok=(0, 1, 128))
    out = out.decode("ascii", "replace").strip()
    return out or None


def verify_entry(repo_path: Path, entry: Entry) -> None:
    """The entry's synthetic base and head exist in ``repo_path`` with the
    recorded trees; BundleError naming the entry otherwise."""
    checks = (("synthetic_base", "base_tree"), ("synthetic_head", "tree_sha"))
    wanted = [(_sha(entry, c), c, _sha(entry, t), t) for c, t in checks]
    try:
        for commit, commit_key, tree, tree_key in wanted:
            got = _tree(repo_path, commit)
            if got is None:
                raise BundleError(f"{entry.name}: {commit_key} {commit} is not in the bundle")
            if got != tree:
                raise BundleError(f"{entry.name}: {commit_key}'s tree {got} is not the recorded "
                                  f"{tree_key} {tree}")
    except GitGuardError as err:
        raise BundleError(f"{entry.name}: {err}") from err
