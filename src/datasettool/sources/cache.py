"""Download cache of source resources (spec 004, R2).

Each resource is cached at <cache>/<source_id>/<filename>, with <filename>.meta.json next to it.

Ported from BenchCommons/dataset-names@e7e8405 src/namescommons/cache.py.
"""

import hashlib
import json
import os
import re
import secrets
import stat
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path

try:
    import fcntl
except ImportError:  # no flock (Windows): temporary files are never removed by the cleanup (R2.5)
    fcntl = None

from datasettool import REPOSITORY, __version__
from datasettool.sources.adapters import ID_PATTERN, Resource, is_safe_filename

BLOCK = 1 << 16
BACKOFF = 2.0  # seconds before the second attempt; doubles at each new attempt


def make_user_agent(name: str, version: str, url: str) -> str:
    """User-Agent that tells upstream operators who is downloading: '<name>/<version> (+<url>)'."""
    return f"{name}/{version} (+{url})"


DEFAULT_USER_AGENT = make_user_agent("tools-dataset", __version__, REPOSITORY)


class FetchError(Exception):
    """Failure to obtain a resource, from the network or from the cache."""


class BlockedError(FetchError):
    """The server returned an HTML page instead of the file (R2.6); retrying does not help."""


_PAGES = (".html", ".htm")


def cached_path(cache_dir: Path, source_id: str, filename: str) -> Path:
    """<cache_dir>/<source_id>/<filename>; ValueError unless both parts are safe and the path stays in the cache."""
    if not isinstance(source_id, str) or not ID_PATTERN.fullmatch(source_id):
        raise ValueError(f"invalid source id {source_id!r} (use [a-z0-9]+(-[a-z0-9]+)*)")
    if not is_safe_filename(filename):
        raise ValueError(f"invalid file name {filename!r} for the cache")
    root = Path(cache_dir)
    path = root / source_id / filename
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"{path} resolves outside the cache {root}")
    return path


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def _same_file(path: Path, fd: int) -> bool:
    """True when path (not followed) still names the open file fd."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    own = os.fstat(fd)
    return (st.st_dev, st.st_ino) == (own.st_dev, own.st_ino)


def _create_temp(dest: Path) -> tuple[Path, int]:
    """Create a new, unique `<name>.<random>.part` next to dest and return it open for writing (R2.5).

    The file is created exclusively and without following links, so a file or symbolic link
    already at that name is never opened. `.part` names are never resource names (R4.2).
    The caller keeps the descriptor open until the file is renamed into place or removed: the
    exclusive flock on it tells `_remove_stale` that a live download owns the file.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
    while True:
        tmp = dest.with_name(f"{dest.name}.{secrets.token_hex(8)}.part")
        try:
            fd = os.open(tmp, flags, 0o666)
        except FileExistsError:
            continue
        if fcntl is None:
            return tmp, fd
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A cleanup locked the new file between os.open and flock and is removing it: use another name.
            os.close(fd)
            continue
        except OSError:
            return tmp, fd  # no flock on this file system: the cleanup cannot lock it either, so it keeps it
        if _same_file(tmp, fd):
            return tmp, fd
        os.close(fd)  # removed by a cleanup before the lock was taken: use another name


def _stale_pattern(name: str) -> re.Pattern:
    """Temporary names of one resource: unique (`.<16 hex>.part`) and legacy 0.1.0 (`.part`), body and metadata."""
    return re.compile(rf"{re.escape(name)}(\.meta\.json)?(\.[0-9a-f]{{16}})?\.part")


def _remove_stale(dest: Path) -> int:
    """Remove the temporary files of dest's resource that no live download owns (R2.5); return how many.

    Only names in dest's own directory (<cache>/<source_id>/) that match the resource's temporary
    names are considered. A symbolic link or another non-regular file at such a name is never a
    temporary file of a download, so the name itself is unlinked and its target is never opened. A
    regular file is removed only if this process can take its exclusive flock: a live download holds
    that lock until it renames or removes the file, and the kernel releases it when the process dies.
    """
    if fcntl is None:
        return 0
    pattern = _stale_pattern(dest.name)
    try:
        names = os.listdir(dest.parent)
    except OSError:
        return 0  # best effort: the download that follows reports any real problem with the directory
    removed = 0
    for name in names:
        if not pattern.fullmatch(name):
            continue
        path = dest.parent / name
        try:
            mode = os.lstat(path).st_mode
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                os.unlink(path)  # a link or a special file: unlink the name, never its target
                removed += 1
                continue
            fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | getattr(os, "O_NONBLOCK", 0))
        except OSError:
            continue  # vanished, replaced by a link since lstat, or not ours to remove: leave it
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue  # a live download owns it (or this file system has no flock)
            if _same_file(path, fd):
                os.unlink(path)
                removed += 1
        except OSError:
            continue
        finally:
            os.close(fd)
    return removed


def _commit(fh, tmp: Path, dest: Path) -> None:
    """Rename the temporary file tmp, open as fh, to dest (R2.5).

    With flock, fh stays open across the rename, so the lock that marks tmp as owned is held until
    tmp no longer exists under its temporary name. Without flock (Windows), nothing is locked, and
    an open file cannot be renamed there, so fh is closed first.
    """
    fh.flush()
    if fcntl is None:
        fh.close()
    os.replace(tmp, dest)


def _write_atomic(dest: Path, content: bytes) -> None:
    tmp, fd = _create_temp(dest)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            _commit(fh, tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _download(url: str, dest: Path, timeout: float, user_agent: str) -> dict:
    """Download url to dest through a temporary file; return the metadata."""
    tmp = fh = None
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    h = hashlib.sha256()
    size = 0
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content_type = response.headers.get_content_type()  # lowercase, without parameters
            if content_type == "text/html" and not dest.name.lower().endswith(_PAGES):
                raise BlockedError(f"the server returned an HTML page ({content_type}) instead of {dest.name}")
            tmp, fd = _create_temp(dest)
            # Kept open (and so locked) until the rename: see _remove_stale.
            fh = os.fdopen(fd, "wb")
            announced = response.headers.get("Content-Length")
            while block := response.read(BLOCK):
                fh.write(block)
                h.update(block)
                size += len(block)
        # Flushed before anything in the cache changes: a full disk here keeps the previous version
        # and its metadata (R2.5). _commit flushes again, which is then a no-op.
        fh.flush()
        if announced is not None:
            try:
                expected = int(announced)
            except ValueError:
                raise FetchError(f"Content-Length {announced!r} is invalid for {url}") from None
            if size != expected:
                raise FetchError(f"incomplete download of {url}: {size} of {announced} bytes")
        meta = {
            "url": url,
            "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "sha256": h.hexdigest(),
            "size": size,
        }
        # The old metadata goes before the new file comes in: a failure in between leaves the file
        # without metadata (the same state as a file saved by hand), never metadata describing another file.
        meta_file = dest.with_name(dest.name + ".meta.json")
        meta_file.unlink(missing_ok=True)
        _commit(fh, tmp, dest)
        _write_atomic(meta_file, (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return meta
    finally:
        if fh is not None and fcntl is None:
            fh.close()  # without flock (Windows), an open file can be neither renamed nor removed
        if tmp is not None:
            tmp.unlink(missing_ok=True)  # with flock, removed while still locked
        if fh is not None:
            fh.close()


def _final(e: Exception) -> bool:
    """A 4xx (except 408 and 429) is a final answer from the server: trying again changes nothing."""
    return isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500 and e.code not in (408, 429)


def fetch_resource(
    cache_dir: Path,
    source_id: str,
    resource: Resource,
    *,
    refresh: bool = False,
    offline: bool = False,
    timeout: float = 60.0,
    attempts: int = 3,
    backoff: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    user_agent: str | None = None,
) -> Path:
    """Path of the resource in the cache, downloading it when needed (R2)."""
    if attempts < 1:
        raise ValueError(f"attempts must be at least 1, got {attempts}")
    backoff = BACKOFF if backoff is None else backoff
    user_agent = DEFAULT_USER_AGENT if user_agent is None else user_agent
    if offline and refresh:
        raise ValueError("--offline and --refresh are incompatible")
    dest = cached_path(cache_dir, source_id, resource.filename)
    if dest.is_file() and not refresh:
        return dest
    if offline:
        raise FetchError(f"{dest} missing from the cache and --offline prevents the download")
    dest.parent.mkdir(parents=True, exist_ok=True)
    _remove_stale(dest)
    last: Exception | None = None
    for i in range(attempts):
        try:
            _download(resource.url, dest, timeout, user_agent)
            return dest
        except BlockedError as e:
            raise BlockedError(
                f"failed to download {resource.url}: {e}, probably an automatic-download block: "
                f"download the file with a browser, save it at {dest} and rerun with --offline"
            ) from e
        except (OSError, HTTPException, FetchError) as e:
            last = e
            done = i + 1
            if _final(e):
                break
            if done < attempts:
                sleep(backoff * 2**i)
    message = f"failed to download {resource.url} after {done} attempt(s): {last}"
    if isinstance(last, urllib.error.HTTPError) and last.code == 403:
        message += (
            "; the server refused the automatic download: download the file with a browser, "
            f"save it at {dest} and rerun with --offline"
        )
    raise FetchError(message)
