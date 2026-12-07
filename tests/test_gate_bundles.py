"""The replay corpus's bundles: fetched once, verified by size and sha256 on
every use, cached, and checked out at the entry's recorded tree (cm-8ap.12;
spec v1.21 §11 "Replay corpus", E5-R26)."""

from __future__ import annotations

import io
import json
import os

import pytest

from curamoir.gate.bundles import (
    Bundle,
    BundleError,
    cache_dir,
    fetch,
    import_bundle,
    load_bundles,
    verify_entry,
)
from curamoir.gate.corpus import corpus_root, load_corpus, load_entry
from tests.corpus_fixtures import bundle_meta, make_bundle, write_entry
from tests.repo_root import REPO_ROOT


class Opener:
    """Serves bytes as urlopen would, counting calls and bytes read."""

    def __init__(self, data: bytes):
        self.data = data
        self.calls: list = []
        self.read_bytes = 0

    def __call__(self, url, timeout=None):
        self.calls.append((url, timeout))
        opener = self

        class Response(io.BytesIO):
            def read(self, n=-1):
                chunk = super().read(n)
                opener.read_bytes += len(chunk)
                return chunk

            def read1(self, n=-1):
                chunk = super().read1(n)
                opener.read_bytes += len(chunk)
                return chunk

        return Response(self.data)


@pytest.fixture
def made(tmp_path):
    return make_bundle(tmp_path / "src")


def _bundle(made, **over):
    fields = {"repo": made["repo"], "url": "https://example.invalid/demo.bundle",
              "sha256": made["sha256"], "size": made["size"], "release_tag": "corpus-v1"}
    fields.update(over)
    return Bundle(**fields)


def _leftovers(cache):
    """The cache's files, the per-bundle lock files aside."""
    return sorted(p.name for p in cache.rglob("*") if p.is_file() and p.suffix != ".lock")


def test_a_fetched_bundle_is_verified_and_cached(tmp_path, made):
    opener = Opener(made["data"])
    cache = tmp_path / "cache"
    path = fetch(_bundle(made), cache, opener=opener)
    assert path == cache / "corpus-v1" / "demo.bundle"
    assert path.read_bytes() == made["data"]
    assert opener.calls == [("https://example.invalid/demo.bundle", 60)]
    assert fetch(_bundle(made), cache, opener=opener) == path
    assert len(opener.calls) == 1
    assert _leftovers(cache) == ["demo.bundle"]


def test_a_sha256_mismatch_is_refused_and_leaves_nothing(tmp_path, made):
    cache = tmp_path / "cache"
    with pytest.raises(BundleError, match=r"demo.*sha256"):
        fetch(_bundle(made, sha256="0" * 64), cache, opener=Opener(made["data"]))
    assert _leftovers(cache) == []


def test_a_short_download_is_refused_and_leaves_nothing(tmp_path, made):
    cache = tmp_path / "cache"
    with pytest.raises(BundleError, match=r"demo.*size"):
        fetch(_bundle(made), cache, opener=Opener(made["data"][:-1]))
    assert _leftovers(cache) == []


def test_an_oversized_download_is_stopped_and_removed(tmp_path, made):
    cache = tmp_path / "cache"
    opener = Opener(made["data"] + b"x" * (10 * 1024 * 1024))
    with pytest.raises(BundleError, match=r"demo.*size"):
        fetch(_bundle(made), cache, opener=opener)
    assert opener.read_bytes <= made["size"] + 1
    assert _leftovers(cache) == []


def test_a_corrupt_cached_bundle_is_fetched_again(tmp_path, made):
    cache = tmp_path / "cache"
    opener = Opener(made["data"])
    path = fetch(_bundle(made), cache, opener=opener)
    path.write_bytes(made["data"][:-1] + bytes([made["data"][-1] ^ 1]))
    assert fetch(_bundle(made), cache, opener=opener) == path
    assert len(opener.calls) == 2
    assert path.read_bytes() == made["data"]


def test_a_failed_download_is_a_bundle_error(tmp_path, made):
    def broken(url, timeout=None):
        raise OSError("network is unreachable")
    with pytest.raises(BundleError, match=r"demo.*unreachable"):
        fetch(_bundle(made), tmp_path / "cache", opener=broken)


def _bundles_json(root, **over):
    entry = {"repo": "demo", "asset": "demo.bundle", "sha256": "a" * 64, "size": 10,
             "release_tag": "corpus-v1", "url": "https://example.invalid/demo.bundle",
             "git_version": "git version 2.39.3"}
    entry.update(over)
    root.mkdir(parents=True, exist_ok=True)
    (root / "bundles.json").write_text(json.dumps(
        {"schema_version": 1, "repository": "x/y", "release_tag": "corpus-v1",
         "bundles": [entry]}))
    return root


def test_the_delivered_bundles_json_loads():
    bundles = load_bundles(corpus_root(REPO_ROOT))
    assert len(bundles) == 8
    assert all(b.url.startswith("https://") and b.release_tag == "corpus-v1"
               for b in bundles.values())


def test_a_non_https_url_is_refused(tmp_path):
    root = _bundles_json(tmp_path, url="http://example.invalid/demo.bundle")
    with pytest.raises(BundleError, match=r"demo.*https"):
        load_bundles(root)


@pytest.mark.parametrize("over, said", [
    ({"repo": "../x"}, r"repo '\.\./x' is not a plain name"),
    ({"release_tag": "a/b"}, r"demo: release_tag 'a/b' is not a plain name"),
    ({"sha256": "nothex"}, r"demo: sha256 must be 64 lower-case hex digits"),
    ({"size": 0}, r"demo: size must be a positive integer"),
    ({"size": True}, r"demo: size must be a positive integer"),
])
def test_a_malformed_bundle_record_is_refused(tmp_path, over, said):
    with pytest.raises(BundleError, match=said):
        load_bundles(_bundles_json(tmp_path, **over))


def test_a_repo_listed_twice_is_refused(tmp_path):
    root = _bundles_json(tmp_path)
    data = json.loads((root / "bundles.json").read_text())
    data["bundles"].append(dict(data["bundles"][0]))
    (root / "bundles.json").write_text(json.dumps(data))
    with pytest.raises(BundleError, match=r"demo is listed twice"):
        load_bundles(root)


def test_a_bundles_json_of_another_schema_version_is_refused(tmp_path):
    root = _bundles_json(tmp_path)
    data = json.loads((root / "bundles.json").read_text())
    data["schema_version"] = 2
    (root / "bundles.json").write_text(json.dumps(data))
    with pytest.raises(BundleError, match=r"schema_version must be 1"):
        load_bundles(root)


def test_a_missing_field_is_refused(tmp_path):
    root = _bundles_json(tmp_path)
    data = json.loads((root / "bundles.json").read_text())
    del data["bundles"][0]["sha256"]
    (root / "bundles.json").write_text(json.dumps(data))
    with pytest.raises(BundleError, match=r"sha256"):
        load_bundles(root)


def test_the_cache_follows_xdg(tmp_path):
    assert cache_dir({"XDG_CACHE_HOME": str(tmp_path)}) == tmp_path / "curamoir" / "corpus"
    assert cache_dir({"HOME": str(tmp_path)}) == tmp_path / ".cache" / "curamoir" / "corpus"


def _entry(tmp_path, made, **over):
    meta = bundle_meta(made)
    meta.update(over)
    return load_entry(write_entry(tmp_path / "corpus", "e1", meta_extra=meta))


@pytest.fixture
def imported(tmp_path, made):
    dest = tmp_path / "imported"
    import_bundle(made["path"], dest)
    return dest


def test_an_imported_bundle_verifies_the_entry_and_a_clone_has_its_commits(tmp_path, made,
                                                                            imported):
    from curamoir.git_guard import git, prepare_sandbox
    entry = _entry(tmp_path, made)
    verify_entry(imported, entry)
    sandbox = prepare_sandbox(imported, made["head"], parent=str(tmp_path))
    try:
        assert git(sandbox.path, "rev-parse", "HEAD").decode().strip() == made["head"]
        assert (sandbox.path / "b.py").read_text() == "X = 1\n"
        git(sandbox.path, "cat-file", "-e", f"{made['base']}^{{commit}}")
    finally:
        sandbox.cleanup()


def test_a_head_missing_from_the_bundle_is_refused_by_entry_name(tmp_path, made, imported):
    entry = _entry(tmp_path, made, synthetic_head="1" * 40)
    with pytest.raises(BundleError, match=r"e1: synthetic_head 1{40} is not in the bundle"):
        verify_entry(imported, entry)


def test_a_tree_that_differs_from_tree_sha_is_refused(tmp_path, made, imported):
    entry = _entry(tmp_path, made, tree_sha=made["base_tree"])
    with pytest.raises(BundleError, match=r"e1.*tree"):
        verify_entry(imported, entry)


def test_a_base_tree_that_differs_is_refused(tmp_path, made, imported):
    entry = _entry(tmp_path, made, base_tree=made["tree_sha"])
    with pytest.raises(BundleError, match=r"e1.*base_tree"):
        verify_entry(imported, entry)


def test_a_commit_given_as_an_option_is_refused(tmp_path, made, imported):
    entry = _entry(tmp_path, made, synthetic_head="--output=/tmp/x")
    with pytest.raises(BundleError,
                       match=r"e1: synthetic_head '--output=/tmp/x' is not a commit or tree id"):
        verify_entry(imported, entry)


def test_a_git_failure_while_verifying_is_a_bundle_error_naming_the_entry(tmp_path, made):
    from curamoir.git_guard import GitGuardError
    entry = _entry(tmp_path, made)
    not_a_repo = tmp_path / "missing"
    with pytest.raises(BundleError, match=r"^e1: ") as raised:
        verify_entry(not_a_repo, entry)
    assert isinstance(raised.value.__cause__, GitGuardError)


def test_an_unreadable_bundle_cannot_be_imported(tmp_path):
    from curamoir.git_guard import GitGuardError
    bad = tmp_path / "bad.bundle"
    bad.write_bytes(b"not a bundle")
    with pytest.raises(GitGuardError):
        import_bundle(bad, tmp_path / "imported")


@pytest.mark.skipif(os.environ.get("CURAMOIR_CORPUS_FETCH") != "1",
                    reason="the real corpus-v1 fetch (about 122 MB) runs only with "
                           "CURAMOIR_CORPUS_FETCH=1")
def test_the_real_corpus_v1_bundles_fetch_and_every_entry_checks_out(tmp_path):
    root = corpus_root(REPO_ROOT)
    bundles = load_bundles(root)
    paths = {repo: fetch(b, cache_dir()) for repo, b in bundles.items()}
    repos = {}
    for repo, path in paths.items():
        dest = tmp_path / repo
        dest.mkdir()
        import_bundle(path, dest)
        repos[repo] = dest
    verified, unavailable = [], []
    for entry in load_corpus(root):
        if entry.meta.get("bundle") is None:
            unavailable.append(entry.name)
            continue
        verify_entry(repos[entry.meta["bundle"]["repo"]], entry)
        verified.append(entry.name)
    assert unavailable == ["opensrm-jmy.7"]
    assert len(verified) == 133


def test_a_truncated_http_body_is_a_bundle_error(tmp_path, made):
    import http.client

    class Truncated(io.BytesIO):
        def read(self, n=-1):
            raise http.client.IncompleteRead(b"partial", 10)

        read1 = read  # _download reads with read1 when the response has it

    def opener(url, timeout=None):
        return Truncated(b"")

    cache = tmp_path / "cache"
    with pytest.raises(BundleError, match=r"demo: download from .* failed: IncompleteRead"):
        fetch(_bundle(made), cache, opener=opener)
    assert _leftovers(cache) == []


def test_a_cached_file_removed_by_another_run_is_fetched_not_a_crash(tmp_path, made,
                                                                      monkeypatch):
    from curamoir.gate import bundles as bundles_module
    cache = tmp_path / "cache"
    path = fetch(_bundle(made), cache, opener=Opener(made["data"]))
    path.write_bytes(b"bad")
    real = bundles_module._verified

    def gone_meanwhile(p, b):
        p.unlink()  # as another run removing the same bad file would
        return real(p, b)

    monkeypatch.setattr(bundles_module, "_verified", gone_meanwhile)
    assert fetch(_bundle(made), cache, opener=Opener(made["data"])) == path
    assert path.read_bytes() == made["data"]


def test_stale_partial_downloads_are_removed_on_the_next_fetch(tmp_path, made):
    cache = tmp_path / "cache"
    stale = cache / "corpus-v1" / ".demo.abc123.part"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"x" * 100)
    fetch(_bundle(made), cache, opener=Opener(made["data"]))
    assert _leftovers(cache) == ["demo.bundle"]


def test_a_download_past_its_deadline_is_stopped_and_removed(tmp_path, made, monkeypatch):
    from curamoir.gate import bundles as bundles_module
    clock = iter(range(0, 100_000, 1000))
    monkeypatch.setattr(bundles_module, "_clock", lambda: next(clock))
    monkeypatch.setattr(bundles_module, "CHUNK", 16)
    cache = tmp_path / "cache"
    with pytest.raises(BundleError, match=r"demo.*deadline"):
        fetch(_bundle(made), cache, opener=Opener(made["data"]))
    assert _leftovers(cache) == []


def test_fetches_of_one_bundle_are_serialised_by_a_lock(tmp_path, made, monkeypatch):
    import fcntl

    from curamoir.gate import bundles as bundles_module
    cache = tmp_path / "cache"
    taken = []
    real = fcntl.flock

    def spy(fd, op):
        stat = os.fstat(fd)
        taken.append((op, (stat.st_dev, stat.st_ino)))
        return real(fd, op)

    monkeypatch.setattr(bundles_module.fcntl, "flock", spy)
    fetch(_bundle(made), cache, opener=Opener(made["data"]))
    # The lock is the one file every run shares for this bundle, not one of its own.
    shared = (cache / "corpus-v1" / ".demo.lock").stat()
    assert taken == [(fcntl.LOCK_EX, (shared.st_dev, shared.st_ino))]


def test_a_trickling_server_is_stopped_at_the_deadline_not_at_the_end(tmp_path, made,
                                                                       monkeypatch):
    import http.client
    import socket
    import threading
    import time as real_time

    from curamoir.gate import bundles as bundles_module
    monkeypatch.setattr(bundles_module, "DOWNLOAD_DEADLINE", 0.3)
    ours, theirs = socket.socketpair()
    stop = threading.Event()

    def trickle():
        theirs.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(made["data"]))
        for byte in made["data"][:60]:  # 3 s of bytes, far past the deadline
            if stop.is_set():
                break
            theirs.sendall(bytes([byte]))
            real_time.sleep(0.05)
        theirs.close()

    sender = threading.Thread(target=trickle, daemon=True)
    sender.start()

    def opener(url, timeout=None):
        response = http.client.HTTPResponse(ours)
        response.begin()
        return response

    started = real_time.monotonic()
    try:
        with pytest.raises(BundleError, match="deadline"):
            fetch(_bundle(made), tmp_path / "cache", opener=opener)
        assert real_time.monotonic() - started < 1.5
    finally:
        stop.set()
        sender.join(5)
        ours.close()


def test_the_sweep_leaves_another_repos_partial_download_alone(tmp_path, made):
    cache = tmp_path / "cache"
    other = cache / "corpus-v1" / f".{_bundle(made).repo}.b.k3x9q_2.part"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"in flight")
    fetch(_bundle(made), cache, opener=Opener(made["data"]))
    assert other.exists()


def test_a_symlinked_cache_file_is_replaced_by_a_download(tmp_path, made):
    cache = tmp_path / "cache"
    elsewhere = tmp_path / "elsewhere.bundle"
    elsewhere.write_bytes(made["data"])  # verifies: right size and sha256
    dest = cache / "corpus-v1" / "demo.bundle"
    dest.parent.mkdir(parents=True)
    dest.symlink_to(elsewhere)
    opener = Opener(made["data"])
    assert fetch(_bundle(made), cache, opener=opener) == dest
    assert len(opener.calls) == 1
    assert not dest.is_symlink() and dest.read_bytes() == made["data"]
    assert elsewhere.read_bytes() == made["data"]
