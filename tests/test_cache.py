"""Spec 004, R2: download cache, tested against a local HTTP server.

Ported from BenchCommons/dataset-names@e7e8405 tests/test_cache.py (spec 002 R4, spec 003 R4,
spec 003e R4.1 of dataset-names). Test vectors unchanged; messages in English.
"""

import hashlib
import json
from datetime import datetime

import pytest

import datasettool
from datasettool.sources.adapters import Resource
from datasettool.sources.cache import (
    DEFAULT_USER_AGENT, BlockedError, FetchError, cached_path, fetch_resource, make_user_agent,
)

BODY = "nome,sexo,ano,quantidade\nMARIA,F,2020,100\n".encode()


def _resource(server, path="/a.csv", body=BODY):
    server.files[path] = body
    return Resource(server.url(path), path.lstrip("/"))


def test_downloads_and_writes_metadata(server, tmp_path):
    dest = fetch_resource(tmp_path, "exemplo", _resource(server))
    assert dest == tmp_path / "exemplo" / "a.csv" == cached_path(tmp_path, "exemplo", "a.csv")
    assert dest.read_bytes() == BODY
    meta = json.loads((tmp_path / "exemplo" / "a.csv.meta.json").read_text(encoding="utf-8"))
    assert set(meta) == {"url", "downloaded_at", "sha256", "size"}
    assert meta["url"] == server.url("/a.csv")
    assert meta["sha256"] == hashlib.sha256(BODY).hexdigest()
    assert meta["size"] == len(BODY)
    assert datetime.fromisoformat(meta["downloaded_at"]).tzinfo is not None


def test_default_user_agent_identifies_dataset_tool(server, tmp_path):
    fetch_resource(tmp_path, "exemplo", _resource(server))
    agent = server.requests[0][1]
    assert agent == DEFAULT_USER_AGENT
    assert agent == f"tools-dataset/{datasettool.__version__} (+https://github.com/BenchCommons/tools-dataset)"


def test_user_agent_identifies_the_dataset_and_its_repository(server, tmp_path):
    # dataset-names' header, byte for byte: namescommons/<version> (+<repo>).
    agent = make_user_agent("namescommons", "0.1.0", "https://github.com/BenchCommons/dataset-names")
    fetch_resource(tmp_path, "exemplo", _resource(server), user_agent=agent)
    sent = server.requests[0][1]
    assert sent == "namescommons/0.1.0 (+https://github.com/BenchCommons/dataset-names)"
    assert sent.startswith("namescommons/")
    assert "https://github.com/BenchCommons/dataset-names" in sent


def test_cached_file_is_not_downloaded_again(server, tmp_path):
    r = _resource(server)
    fetch_resource(tmp_path, "exemplo", r)
    fetch_resource(tmp_path, "exemplo", r)
    assert server.paths() == ["/a.csv"]


def test_refresh_downloads_again(server, tmp_path):
    r = _resource(server)
    fetch_resource(tmp_path, "exemplo", r)
    server.files["/a.csv"] = b"novo\n"
    dest = fetch_resource(tmp_path, "exemplo", r, refresh=True)
    assert server.paths() == ["/a.csv", "/a.csv"]
    assert dest.read_bytes() == b"novo\n"
    meta = json.loads((tmp_path / "exemplo" / "a.csv.meta.json").read_text(encoding="utf-8"))
    assert meta["size"] == 5


def test_offline_uses_the_cache_without_network(server, tmp_path):
    r = _resource(server)
    fetch_resource(tmp_path, "exemplo", r)
    assert fetch_resource(tmp_path, "exemplo", r, offline=True).read_bytes() == BODY
    assert server.paths() == ["/a.csv"]


def test_offline_without_cache_fails_without_network(server, tmp_path):
    with pytest.raises(FetchError, match="a.csv missing from the cache and --offline"):
        fetch_resource(tmp_path, "exemplo", _resource(server), offline=True)
    assert server.requests == []


def test_offline_and_refresh_together_are_refused(server, tmp_path):
    with pytest.raises(ValueError, match="incompatible"):
        fetch_resource(tmp_path, "exemplo", _resource(server), offline=True, refresh=True)


def test_interrupted_download_does_not_stay_in_the_cache(server, tmp_path):
    r = _resource(server)
    server.truncated.add("/a.csv")
    with pytest.raises(FetchError, match="incomplete"):
        fetch_resource(tmp_path, "exemplo", r, backoff=0)
    assert list((tmp_path / "exemplo").iterdir()) == []


def test_interrupted_refresh_keeps_the_previous_version(server, tmp_path):
    r = _resource(server)
    fetch_resource(tmp_path, "exemplo", r)
    server.files["/a.csv"] = b"versao nova que nao chega inteira\n"
    server.truncated.add("/a.csv")
    with pytest.raises(FetchError):
        fetch_resource(tmp_path, "exemplo", r, refresh=True, backoff=0)
    assert (tmp_path / "exemplo" / "a.csv").read_bytes() == BODY
    assert sorted(p.name for p in (tmp_path / "exemplo").iterdir()) == ["a.csv", "a.csv.meta.json"]


def test_three_attempts_with_growing_wait(server, tmp_path):
    r = _resource(server)
    server.failures["/a.csv"] = 2
    waits = []
    dest = fetch_resource(tmp_path, "exemplo", r, backoff=1.0, sleep=waits.append)
    assert dest.read_bytes() == BODY
    assert waits == [1.0, 2.0]
    assert server.paths() == ["/a.csv"] * 3


def test_gives_up_after_three_attempts(server, tmp_path):
    r = _resource(server)
    server.failures["/a.csv"] = 5
    waits = []
    with pytest.raises(FetchError, match="after 3 attempt.*500"):
        fetch_resource(tmp_path, "exemplo", r, backoff=1.0, sleep=waits.append)
    assert waits == [1.0, 2.0]
    assert len(server.requests) == 3
    assert not (tmp_path / "exemplo" / "a.csv").exists()


def test_default_backoff_is_two_seconds_doubling(server, tmp_path):
    r = _resource(server)
    server.failures["/a.csv"] = 5
    waits = []
    with pytest.raises(FetchError):
        fetch_resource(tmp_path, "exemplo", r, sleep=waits.append)
    assert waits == [2.0, 4.0]


def test_timeout(server, tmp_path):
    r = _resource(server)
    server.slow["/a.csv"] = 1.0
    with pytest.raises(FetchError, match="after 1 attempt"):
        fetch_resource(tmp_path, "exemplo", r, timeout=0.2, attempts=1)
    assert not (tmp_path / "exemplo" / "a.csv").exists()


def _failing(server, path, *codes):
    server.responses[path] = list(codes)
    return _resource(server, path)


@pytest.mark.parametrize("code", [400, 401, 403, 404, 410])
def test_4xx_is_not_retried(server, tmp_path, code):
    r = _failing(server, "/a.csv", code, code, code)
    waits = []
    with pytest.raises(FetchError, match=f"after 1 attempt.*{code}"):
        fetch_resource(tmp_path, "exemplo", r, backoff=1.0, sleep=waits.append)
    assert len(server.requests) == 1
    assert waits == []


@pytest.mark.parametrize("code", [408, 429, 500, 503])
def test_408_429_and_5xx_are_retried(server, tmp_path, code):
    r = _failing(server, "/a.csv", code, code)
    assert fetch_resource(tmp_path, "exemplo", r, backoff=0).read_bytes() == BODY
    assert len(server.requests) == 3


def test_error_other_than_403_has_no_cache_hint(server, tmp_path):
    r = _failing(server, "/a.csv", 404)
    with pytest.raises(FetchError) as e:
        fetch_resource(tmp_path, "exemplo", r, backoff=0)
    assert "browser" not in str(e.value) and "--offline" not in str(e.value)


def test_403_has_the_cache_hint(server, tmp_path):
    r = _failing(server, "/a.csv", 403)
    with pytest.raises(FetchError, match="download the file with a browser") as e:
        fetch_resource(tmp_path, "exemplo", r, backoff=0)
    assert f"save it at {tmp_path / 'exemplo' / 'a.csv'} and rerun with --offline" in str(e.value)


def test_malformed_content_length_is_a_fetch_error(server, tmp_path):
    r = _resource(server)
    server.content_length["/a.csv"] = "abc"
    with pytest.raises(FetchError, match="Content-Length 'abc' is invalid"):
        fetch_resource(tmp_path, "exemplo", r, backoff=0, attempts=1)
    assert list((tmp_path / "exemplo").iterdir()) == []


@pytest.mark.parametrize("n", [0, -1])
def test_attempts_below_one_are_refused(server, tmp_path, n):
    with pytest.raises(ValueError, match="attempts"):
        fetch_resource(tmp_path, "exemplo", _resource(server), attempts=n)
    assert server.requests == []


def test_failed_swap_on_refresh_never_leaves_metadata_describing_another_file(server, tmp_path, monkeypatch):
    """The data file swap fails: the metadata next to it must never describe a file that is not there."""
    import os

    r = _resource(server)
    fetch_resource(tmp_path, "exemplo", r)
    old = (tmp_path / "exemplo" / "a.csv").read_bytes()
    server.files["/a.csv"] = b"versao nova\n"
    real = os.replace

    def fail_on_data_swap(src, dst):
        if os.path.basename(dst) == "a.csv":
            raise OSError("disk full")
        return real(src, dst)

    monkeypatch.setattr("datasettool.sources.cache.os.replace", fail_on_data_swap)
    with pytest.raises(FetchError, match="disk full"):
        fetch_resource(tmp_path, "exemplo", r, refresh=True, attempts=1)
    assert (tmp_path / "exemplo" / "a.csv").read_bytes() == old
    meta = tmp_path / "exemplo" / "a.csv.meta.json"
    assert not meta.exists() or json.loads(meta.read_text(encoding="utf-8"))["sha256"] == hashlib.sha256(old).hexdigest()


# A server answering 200 with an HTML block page instead of the file (dataset-names spec 003e, R4.1) --

CHALLENGE = b"<!DOCTYPE html>\n<html><head><title>Pardon Our Interruption</title></head><body></body></html>\n"


def test_html_page_instead_of_the_file_does_not_enter_the_cache(server, tmp_path):
    resource = _resource(server, body=CHALLENGE)
    server.content_types["/a.csv"] = "text/html; charset=UTF-8"
    with pytest.raises(BlockedError) as e:
        fetch_resource(tmp_path, "exemplo", resource, backoff=0)
    message = str(e.value)
    assert "HTML page (text/html) instead of a.csv" in message
    assert server.url("/a.csv") in message
    assert f"save it at {tmp_path / 'exemplo' / 'a.csv'} and rerun with --offline" in message
    assert server.paths() == ["/a.csv"]
    assert sorted(p.name for p in (tmp_path / "exemplo").iterdir()) == []


def test_html_is_accepted_when_the_resource_is_html(server, tmp_path):
    resource = _resource(server, path="/pagina.html", body=CHALLENGE)
    server.content_types["/pagina.html"] = "Text/HTML"
    assert fetch_resource(tmp_path, "exemplo", resource).read_bytes() == CHALLENGE


def test_csv_served_as_text_csv_is_still_accepted(server, tmp_path):
    resource = _resource(server)
    server.content_types["/a.csv"] = "text/csv; charset=utf-8"
    assert fetch_resource(tmp_path, "exemplo", resource).read_bytes() == BODY


# Path traversal (review of PR #7): source ids and file names never leave the cache --------------

@pytest.mark.parametrize("source_id", ["..", "../x", "a/b", "", ".", "Us-Ssa", "us_ssa", "/etc"])
def test_invalid_source_id_is_refused(tmp_path, source_id):
    with pytest.raises(ValueError, match="source id"):
        cached_path(tmp_path, source_id, "a.csv")


@pytest.mark.parametrize("filename", ["/etc/passwd", "../secret", "a/b.csv", "..", ".hidden", "a.csv.part",
                                      "a.csv.meta.json", "", "a\\b.csv", "a\x00.csv"])
def test_invalid_filename_is_refused(tmp_path, filename):
    with pytest.raises(ValueError, match="file name"):
        cached_path(tmp_path, "src", filename)


def test_offline_fetch_cannot_read_outside_the_cache(server, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (tmp_path / "secret").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        fetch_resource(cache, "..", Resource(server.url("/secret"), "secret"), offline=True)
    assert server.requests == []


def test_symlinked_source_directory_leaving_the_cache_is_refused(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (cache / "src").symlink_to(outside)
    with pytest.raises(ValueError, match="outside the cache"):
        cached_path(cache, "src", "a.csv")


# Temporary files never follow links (issue #14): R2.5 ---------------------------------------------

def _plant(cache, name, target):
    (cache / "src").mkdir(parents=True, exist_ok=True)
    (cache / "src" / name).symlink_to(target)


def test_planted_part_symlinks_are_not_followed(server, tmp_path):
    cache = tmp_path / "cache"
    outside = tmp_path / "outside"
    outside.mkdir()
    body_target, meta_target = outside / "body", outside / "meta"
    body_target.write_text("KEEP-BODY", encoding="utf-8")
    meta_target.write_text("KEEP-META", encoding="utf-8")
    _plant(cache, "a.csv.part", body_target)
    _plant(cache, "a.csv.meta.json.part", meta_target)
    dest = fetch_resource(cache, "src", _resource(server))
    assert body_target.read_text(encoding="utf-8") == "KEEP-BODY"
    assert meta_target.read_text(encoding="utf-8") == "KEEP-META"
    assert dest.read_bytes() == BODY and not dest.is_symlink()
    meta = dest.with_name("a.csv.meta.json")
    assert not meta.is_symlink() and json.loads(meta.read_text(encoding="utf-8"))["size"] == len(BODY)


def test_dangling_part_symlink_does_not_create_its_target(server, tmp_path):
    cache = tmp_path / "cache"
    target = tmp_path / "outside" / "created"
    target.parent.mkdir()
    _plant(cache, "a.csv.part", target)
    fetch_resource(cache, "src", _resource(server))
    assert not target.exists()


def test_no_temporary_file_is_left_after_success_or_failure(server, tmp_path):
    fetch_resource(tmp_path, "src", _resource(server))
    server.truncated.add("/b.csv")
    bad = _resource(server, "/b.csv")
    with pytest.raises(FetchError):
        fetch_resource(tmp_path, "src", bad, attempts=1)
    assert sorted(p.name for p in (tmp_path / "src").iterdir()) == ["a.csv", "a.csv.meta.json"]


# Cleanup of temporary files left by crashed downloads (issue #17): R2.5 ---------------------------
#
# A live download holds an exclusive flock on its temporary file until it renames or removes it; the
# kernel releases the lock when the process dies, even on SIGKILL. The cleanup that runs before each
# download removes only the temporary files of that resource whose lock it can take.

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HEX = "0123456789abcdef"
LARGE = b"x" * (1 << 20)  # large enough that half of it is written to the temporary file at once

_CHILD = """
import sys
from pathlib import Path
from datasettool.sources.adapters import Resource
from datasettool.sources.cache import fetch_resource
cache, url = sys.argv[1], sys.argv[2]
fetch_resource(Path(cache), "src", Resource(url, "a.csv"), attempts=1, timeout=60)
"""


def _parts(cache):
    return sorted(p.name for p in (cache / "src").iterdir() if p.name.endswith(".part"))


def _start_stalled_download(server, cache):
    """A child process downloading /a.csv, stopped in the middle of the body; returns it with its temporary file."""
    server.files["/a.csv"] = LARGE
    server.stalled["/a.csv"] = server.stalled.get("/a.csv", 0) + 1
    before = set(_parts(cache)) if (cache / "src").exists() else set()
    child = subprocess.Popen([sys.executable, "-c", _CHILD, str(cache), server.url("/a.csv")])
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if (cache / "src").exists():
            new = [n for n in _parts(cache) if n not in before and n.startswith("a.csv.") and len(n) == 27]
            if new and (cache / "src" / new[0]).stat().st_size > 0:
                return child, new[0]
        time.sleep(0.02)
    child.kill()
    raise AssertionError("the child download never wrote its temporary file")


def _crash(child):
    child.send_signal(signal.SIGKILL)
    child.wait(timeout=10)


def test_stale_unique_and_legacy_temporaries_are_removed_before_a_download(server, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    stale = [f"a.csv.{HEX}.part", f"a.csv.meta.json.{HEX}.part", "a.csv.part", "a.csv.meta.json.part"]
    kept = [f"b.csv.{HEX}.part", "b.csv.part", f"a.csv.x.{HEX}.part", "a.csv.0123456789abcdeg.part", "notes.txt"]
    for name in stale + kept:
        (src / name).write_text("left by a crash", encoding="utf-8")
    fetch_resource(tmp_path, "src", _resource(server))
    assert sorted(p.name for p in src.iterdir()) == sorted(["a.csv", "a.csv.meta.json"] + kept)


def test_cleanup_runs_on_refresh_but_not_when_the_file_is_served_from_the_cache(server, tmp_path):
    r = _resource(server)
    fetch_resource(tmp_path, "src", r)
    (tmp_path / "src" / f"a.csv.{HEX}.part").write_text("stale", encoding="utf-8")
    fetch_resource(tmp_path, "src", r)
    assert _parts(tmp_path) == [f"a.csv.{HEX}.part"]  # no download, no cleanup
    fetch_resource(tmp_path, "src", r, refresh=True)
    assert _parts(tmp_path) == []


def test_temporary_file_of_a_live_download_is_kept(server, tmp_path):
    child, live = _start_stalled_download(server, tmp_path)
    try:
        inode = (tmp_path / "src" / live).stat().st_ino
        fetch_resource(tmp_path, "src", Resource(server.url("/a.csv"), "a.csv"))  # a second download, not stalled
        assert (tmp_path / "src" / "a.csv").read_bytes() == LARGE
        assert _parts(tmp_path) == [live] and (tmp_path / "src" / live).stat().st_ino == inode
        assert child.poll() is None
    finally:
        _crash(child)
    # Once its process is dead, the same file is stale and the next download removes it.
    fetch_resource(tmp_path, "src", Resource(server.url("/a.csv"), "a.csv"), refresh=True)
    assert _parts(tmp_path) == []


def test_repeated_crashes_leave_at_most_the_last_crashed_download(server, tmp_path):
    seen = set()
    for _ in range(5):
        child, part = _start_stalled_download(server, tmp_path)
        _crash(child)
        seen.add(part)
        assert _parts(tmp_path) == [part]  # the files of every earlier crash are gone
    assert len(seen) == 5
    fetch_resource(tmp_path, "src", Resource(server.url("/a.csv"), "a.csv"))
    assert _parts(tmp_path) == []
    assert (tmp_path / "src" / "a.csv").read_bytes() == LARGE


def test_symlinks_at_temporary_names_are_unlinked_without_touching_their_targets(server, tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "target"
    target.write_text("KEEP", encoding="utf-8")
    target_dir = outside / "dir"
    target_dir.mkdir()
    (target_dir / "inner").write_text("KEEP", encoding="utf-8")
    (src / "a.csv.part").symlink_to(target)
    (src / f"a.csv.{HEX}.part").symlink_to(target_dir)
    (src / "a.csv.meta.json.part").symlink_to(outside / "missing")
    fetch_resource(tmp_path, "src", _resource(server))
    assert _parts(tmp_path) == []
    assert target.read_text(encoding="utf-8") == "KEEP"
    assert (target_dir / "inner").read_text(encoding="utf-8") == "KEEP"
    assert not (outside / "missing").exists()


def test_directory_at_a_temporary_name_is_left_alone(server, tmp_path):
    (tmp_path / "src" / f"a.csv.{HEX}.part").mkdir(parents=True)
    (tmp_path / "src" / f"a.csv.{HEX}.part" / "inner").write_text("KEEP", encoding="utf-8")
    fetch_resource(tmp_path, "src", _resource(server))
    assert (tmp_path / "src" / f"a.csv.{HEX}.part" / "inner").read_text(encoding="utf-8") == "KEEP"


def test_new_temporary_file_taken_by_a_cleanup_before_it_is_locked_is_replaced(tmp_path, monkeypatch):
    """The window between os.open and flock in _create_temp: a cleanup locks and removes the new file."""
    from datasettool.sources import cache

    dest = tmp_path / "a.csv"
    real_open = os.open
    stolen = []

    def open_then_steal(path, flags, *args):
        fd = real_open(path, flags, *args)
        if not stolen and flags & os.O_CREAT:
            stolen.append(None)
            stolen[0] = cache._remove_stale(dest)  # the file is not locked yet, so it looks stale
        return fd

    monkeypatch.setattr(cache.os, "open", open_then_steal)
    tmp, fd = cache._create_temp(dest)
    try:
        assert stolen == [1]
        assert tmp.exists()  # a second name, created and locked after the first one was taken
        assert cache._remove_stale(dest) == 0  # now locked: a cleanup keeps it
        assert tmp.exists()
    finally:
        os.close(fd)


def test_without_flock_nothing_is_removed(server, tmp_path, monkeypatch):
    from datasettool.sources import cache

    monkeypatch.setattr(cache, "fcntl", None)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.csv.part").write_text("stale", encoding="utf-8")
    fetch_resource(tmp_path, "src", _resource(server))
    assert _parts(tmp_path) == ["a.csv.part"]


def _track_handles(monkeypatch, cache):
    """Record the file objects the cache opens on temporary files, and every rename it makes."""
    handles, renames = [], []
    real_fdopen, real_replace = os.fdopen, os.replace

    def fdopen(fd, *args, **kwargs):
        fh = real_fdopen(fd, *args, **kwargs)
        handles.append(fh)
        return fh

    def replace(src, dst):
        renames.append((os.path.basename(src), [fh.closed for fh in handles]))
        return real_replace(src, dst)

    monkeypatch.setattr(cache.os, "fdopen", fdopen)
    monkeypatch.setattr(cache.os, "replace", replace)
    return renames


def test_without_flock_the_temporary_file_is_closed_before_the_rename(server, tmp_path, monkeypatch):
    """Windows cannot rename an open file, so without flock every handle is closed before os.replace."""
    from datasettool.sources import cache

    monkeypatch.setattr(cache, "fcntl", None)
    renames = _track_handles(monkeypatch, cache)
    dest = fetch_resource(tmp_path, "src", _resource(server))
    assert dest.read_bytes() == BODY
    assert [name.split(".")[-1] for name, _ in renames] == ["part", "part"]  # body, then metadata
    assert all(all(closed) for _, closed in renames)
    assert _parts(tmp_path) == []


def test_with_flock_the_temporary_file_stays_locked_until_the_rename(server, tmp_path, monkeypatch):
    import fcntl

    from datasettool.sources import cache

    real_replace = os.replace
    checked = []

    def replace(src, dst):
        fd = os.open(src, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):  # a cleanup could not take it right before the rename
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        checked.append(os.path.basename(src))
        return real_replace(src, dst)

    monkeypatch.setattr(cache.os, "replace", replace)
    fetch_resource(tmp_path, "src", _resource(server))
    assert len(checked) == 2 and all(name.endswith(".part") for name in checked)


def test_cleanup_keeps_a_legacy_part_replaced_by_another_file_after_it_was_locked(tmp_path, monkeypatch):
    """The inode guard: a different file that takes the legacy name between open and unlink is kept."""
    import fcntl
    from types import SimpleNamespace

    from datasettool.sources import cache

    dest = tmp_path / "a.csv"
    legacy = tmp_path / "a.csv.part"
    legacy.write_text("OLD", encoding="utf-8")
    newer = tmp_path / "incoming"
    newer.write_text("NEW", encoding="utf-8")

    def flock(fd, op):
        fcntl.flock(fd, op)
        os.replace(newer, legacy)  # the name now names another file

    monkeypatch.setattr(cache, "fcntl", SimpleNamespace(LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB, flock=flock))
    assert cache._remove_stale(dest) == 0
    assert legacy.read_text(encoding="utf-8") == "NEW"


def test_without_flock_a_failed_download_closes_the_temporary_file_before_removing_it(server, tmp_path, monkeypatch):
    """Windows cannot remove an open file either: the failure path must close before unlinking."""
    from datasettool.sources import cache

    monkeypatch.setattr(cache, "fcntl", None)
    handles = []
    real_fdopen, real_unlink = os.fdopen, Path.unlink
    unlinked = []

    def fdopen(fd, *args, **kwargs):
        fh = real_fdopen(fd, *args, **kwargs)
        handles.append(fh)
        return fh

    def unlink(self, *args, **kwargs):
        if self.name.endswith(".part"):
            unlinked.append([fh.closed for fh in handles])
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(cache.os, "fdopen", fdopen)
    monkeypatch.setattr(Path, "unlink", unlink)
    server.truncated.add("/a.csv")
    with pytest.raises(FetchError, match="incomplete download"):
        fetch_resource(tmp_path, "src", _resource(server), attempts=1)
    assert unlinked and all(all(closed) for closed in unlinked)
    assert _parts(tmp_path) == []


def test_failed_flush_on_refresh_keeps_the_previous_data_and_metadata(server, tmp_path, monkeypatch):
    """The body is flushed before the old metadata is removed: a full disk at flush changes nothing."""
    import errno

    from datasettool.sources import cache

    r = _resource(server)
    fetch_resource(tmp_path, "src", r)
    data = tmp_path / "src" / "a.csv"
    meta = tmp_path / "src" / "a.csv.meta.json"
    old_data, old_meta = data.read_bytes(), meta.read_bytes()
    server.files["/a.csv"] = b"new version\n"
    real_fdopen = os.fdopen

    class FullOnFlush:
        def __init__(self, fh):
            self._fh = fh

        def __getattr__(self, name):
            return getattr(self._fh, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._fh.close()

        def flush(self):
            raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cache.os, "fdopen", lambda fd, mode: FullOnFlush(real_fdopen(fd, mode)))
    with pytest.raises(FetchError, match="No space left on device"):
        fetch_resource(tmp_path, "src", r, refresh=True, attempts=1)
    assert data.read_bytes() == old_data
    assert meta.read_bytes() == old_meta
    assert _parts(tmp_path) == []


def test_create_temp_uses_another_name_when_the_new_file_is_already_locked(tmp_path, monkeypatch):
    """The BlockingIOError branch: a cleanup holds the new file's lock, so the creator gives the name up."""
    import errno
    import fcntl
    from types import SimpleNamespace

    from datasettool.sources import cache

    calls = []

    def flock(fd, op):
        calls.append(fd)
        if len(calls) == 1:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        return fcntl.flock(fd, op)

    monkeypatch.setattr(cache, "fcntl", SimpleNamespace(LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB, flock=flock))
    tmp, fd = cache._create_temp(tmp_path / "a.csv")
    try:
        names = sorted(p.name for p in tmp_path.iterdir())
        assert len(calls) == 2 and len(names) == 2 and tmp.name in names  # the given-up name is left to the cleanup
        probe = os.open(tmp, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
    finally:
        os.close(fd)
