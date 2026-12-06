# Copyright (c) 2018 The Pooch Developers.
# Distributed under the terms of the BSD 3-Clause License.
# SPDX-License-Identifier: BSD-3-Clause
#
# This code is part of the Fatiando a Terra project (https://www.fatiando.org)
#
"""
Regression tests for the handoff between registry imports and ordinary fetches
on the same :class:`pooch.Pooch` instance.

These tests exercise the requirements from the registry completeness fix:

* ``load_registry`` and ``load_registry_from_doi`` apply their whole batch
  atomically after successful parsing/population; a bad line or a failing
  file object leaves the previously effective registry untouched and the
  original exception propagates.
* Overlapping imports merge onto the registry that is effective when each
  commit happens; unmentioned entries and custom URLs without a new address
  are preserved.
* ``registry_files``, ``get_url`` and ``is_available`` observe the registry
  effective at call start and never wait for an in-progress import.
* A plain ``fetch(processor=None)`` freezes the entry (URL + digest) at call
  start for the cache check, download and retries. If a successful import
  changes that entry's stored digest after the fetch started -- including a
  change away and back -- the fetch raises ``RuntimeError`` at the cache
  write or hit-confirmation point, writes no cache file and returns no path.
  URL-only changes, changes to other entries, re-importing the same digest
  and failed imports do not invalidate the fetch. Processor fetches keep
  their existing conventions.
"""

import hashlib
import io
import threading

import pytest

from .. import core
from ..core import Pooch

CONTENT_V0 = b"# original tiny data\n1  2  3  4  5  6\n"
CONTENT_V1 = b"# updated tiny data with different bytes\n9  8  7  6  5  4\n"
CONTENT_OTHER = b"some other registry entry\n"


def sha256(data):
    """Return the lowercase SHA256 hex digest of *data*."""
    return hashlib.sha256(data).hexdigest()


HASH_V0 = sha256(CONTENT_V0)
HASH_V1 = sha256(CONTENT_V1)
HASH_OTHER = sha256(CONTENT_OTHER)
HASH_KEEP = sha256(b"keep entry content\n")


def make_downloader(content, entered=None, release=None, seen_urls=None):
    """
    Build a fake downloader that writes *content* to the temp output.

    If *entered* is given, it is set once the download callback is invoked.
    If *release* is given, the callback blocks on it before writing, which
    lets a test interleave a registry import while the fetch is in flight.
    """

    def download(url, output_file, pooch):  # pylint: disable=unused-argument
        if seen_urls is not None:
            seen_urls.append(url)
        if entered is not None:
            entered.set()
        if release is not None:
            assert release.wait(10), "blocking downloader was not released"
        with open(output_file, "wb") as output:
            output.write(content)

    return download


class FetchThread(threading.Thread):
    """Run ``Pooch.fetch`` in a thread and record its result or exception."""

    def __init__(self, pup, fname, **kwargs):
        super().__init__(daemon=True)
        self.pup = pup
        self.fname = fname
        self.kwargs = kwargs
        self.path = None
        self.error = None

    def run(self):
        try:
            self.path = self.pup.fetch(self.fname, **self.kwargs)
        except Exception as error:  # noqa: BLE001 - recorded for assertions
            self.error = error


class ControlledRegistryFile:
    """
    File-like registry source that blocks halfway through iteration.

    The first line is yielded (and parsed into the import's private buffer)
    before ``first_yielded`` is set. The second ``__next__`` call blocks on
    ``allow_second``, simulating a file object that stalls mid-iteration.
    """

    def __init__(self, lines):
        self.lines = lines
        self.index = 0
        self.first_yielded = threading.Event()
        self.allow_second = threading.Event()

    def __iter__(self):
        return self

    def __next__(self):
        if self.index >= len(self.lines):
            raise StopIteration
        if self.index == 1:
            self.first_yielded.set()
            if not self.allow_second.wait(10):
                raise RuntimeError("timed out waiting to resume registry read")
        line = self.lines[self.index]
        self.index += 1
        return line


class RaisingRegistryFile:
    """File-like registry source that raises *error* mid-iteration."""

    def __init__(self, lines, fail_after=1, error=None):
        self.lines = lines
        self.fail_after = fail_after
        self.error = error or RuntimeError("registry file read failed")
        self.index = 0

    def __iter__(self):
        return self

    def __next__(self):
        if self.index >= len(self.lines):
            raise StopIteration
        line = self.lines[self.index]
        self.index += 1
        if self.index == self.fail_after:
            raise self.error
        return line


class ExplodingRepository:
    """Fake data repository whose population writes entries then fails."""

    def __init__(self, entries, fail_after=None, error=None):
        self.entries = entries
        self.fail_after = fail_after
        self.error = error or RuntimeError("repository population failed")
        self.populate_calls = 0

    def populate_registry(self, pooch):
        self.populate_calls += 1
        for index, (name, checksum) in enumerate(self.entries):
            pooch.registry[name] = checksum
            if self.fail_after is not None and index == self.fail_after:
                raise self.error


def test_load_registry_invalid_line_is_atomic(tmp_path):
    """A bad line raises and none of the earlier valid lines are applied."""
    registry_file = tmp_path / "registry-bad.txt"
    registry_file.write_text(
        "added.txt " + HASH_OTHER + "\n" "bad-line.txt one two three four\n",
        encoding="utf-8",
    )
    pup = Pooch(
        path=tmp_path,
        base_url="https://base.example/data/",
        registry={"keep.txt": HASH_KEEP},
        urls={"keep.txt": "https://custom.example/keep.txt"},
    )

    with pytest.raises(OSError, match="Invalid entry in Pooch registry file"):
        pup.load_registry(str(registry_file))

    # The pre-existing registry and custom URL are exactly as before.
    assert pup.registry == {"keep.txt": HASH_KEEP}
    assert pup.urls == {"keep.txt": "https://custom.example/keep.txt"}
    assert pup.registry_files == ["keep.txt"]


def test_load_registry_fileobj_exception_propagates_unchanged_and_is_atomic():
    """A mid-iteration file-object error propagates unchanged."""

    class CustomReadError(Exception):
        """A distinct exception raised by the file object."""

    pup = Pooch(
        path="",
        base_url="",
        registry={"keep.txt": HASH_KEEP},
        urls={"keep.txt": "https://custom.example/keep.txt"},
    )
    bad_file = RaisingRegistryFile(
        ["a.txt " + HASH_V0 + "\n", "b.txt " + HASH_V1 + "\n"],
        fail_after=1,
        error=CustomReadError("mid-read boom"),
    )

    with pytest.raises(CustomReadError, match="mid-read boom"):
        pup.load_registry(bad_file)

    # The first yielded line must not have become visible.
    assert pup.registry == {"keep.txt": HASH_KEEP}
    assert pup.urls == {"keep.txt": "https://custom.example/keep.txt"}


def test_overlapping_imports_merge_on_the_effective_registry(tmp_path):
    """
    A slow import blocked mid-read and a fast import overlap; both commit as
    batches onto the registry effective at commit time and readers never wait.
    """
    pup = Pooch(
        path=tmp_path,
        base_url="https://base.example/data/",
        registry={"keep.txt": HASH_KEEP},
        urls={"keep.txt": "https://custom.example/keep.txt"},
    )
    slow_file = ControlledRegistryFile(
        [
            "a.txt " + HASH_V0 + "\n",
            "slow-only.txt " + HASH_OTHER + "\n",
        ]
    )
    errors = []

    def run_slow_import():
        try:
            pup.load_registry(slow_file)
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    slow_thread = threading.Thread(target=run_slow_import, daemon=True)
    slow_thread.start()
    assert slow_file.first_yielded.wait(5)

    # While the slow import is still reading (nothing committed yet), the
    # public read views see only the previously effective registry and do
    # not block on the stalled file object.
    assert pup.registry == {"keep.txt": HASH_KEEP}
    assert pup.registry_files == ["keep.txt"]
    assert pup.get_url("keep.txt") == "https://custom.example/keep.txt"

    check_calls = []

    def check(url, output_file, pooch, check_only=False):
        check_calls.append((url, output_file, check_only, pooch is pup))
        return True

    assert pup.is_available("keep.txt", downloader=check) is True
    assert check_calls == [("https://custom.example/keep.txt", None, True, True)]

    # A second, complete import commits while the first is stalled. It
    # mentions an overlapping name with its own digest and a new entry.
    pup.load_registry(
        io.StringIO("b.txt " + HASH_OTHER + "\n" + "a.txt " + HASH_V1 + "\n")
    )
    assert pup.registry["b.txt"] == HASH_OTHER
    assert pup.registry["a.txt"] == HASH_V1

    # Release the slow import and let it commit on top of the fast import.
    slow_file.allow_second.set()
    slow_thread.join(10)
    assert not slow_thread.is_alive()
    assert errors == []

    # The slow batch's entries (including its override of a.txt) are merged
    # onto the fast import's committed state: b.txt survives, keep.txt and
    # its custom URL survive, and unmentioned fields are untouched.
    assert pup.registry == {
        "keep.txt": HASH_KEEP,
        "b.txt": HASH_OTHER,
        "a.txt": HASH_V0,
        "slow-only.txt": HASH_OTHER,
    }
    assert pup.urls == {"keep.txt": "https://custom.example/keep.txt"}
    assert sorted(pup.registry_files) == [
        "a.txt",
        "b.txt",
        "keep.txt",
        "slow-only.txt",
    ]


def test_same_name_without_new_url_keeps_custom_url(tmp_path):
    """A two-field re-import updates the digest but retains the custom URL."""
    pup = Pooch(
        path=tmp_path,
        base_url="https://base.example/data/",
        registry={"a.txt": HASH_V0, "other.txt": HASH_OTHER},
        urls={"a.txt": "https://custom.example/a.txt"},
    )

    pup.load_registry(io.StringIO("a.txt " + HASH_V1 + "\n"))
    assert pup.registry["a.txt"] == HASH_V1
    assert pup.urls["a.txt"] == "https://custom.example/a.txt"
    assert pup.get_url("a.txt") == "https://custom.example/a.txt"

    # A three-field line replaces the custom URL.
    pup.load_registry(io.StringIO("a.txt " + HASH_V0 + " https://new.example/a.txt\n"))
    assert pup.urls["a.txt"] == "https://new.example/a.txt"
    assert pup.get_url("a.txt") == "https://new.example/a.txt"

    # Importing only another entry leaves the custom URL alone.
    pup.load_registry(io.StringIO("other.txt " + HASH_V1 + "\n"))
    assert pup.urls["a.txt"] == "https://new.example/a.txt"


def test_load_registry_from_doi_commits_batch_and_merges(monkeypatch, tmp_path):
    """Successful DOI population becomes visible as one merged batch."""
    pup = Pooch(
        path=tmp_path,
        base_url="doi:10.6084/m9.figshare.0000000.v1/",
        registry={"keep.txt": HASH_KEEP},
        urls={"keep.txt": "https://custom.example/keep.txt"},
    )
    repository = ExplodingRepository(
        [
            ("doi-a.txt", "md5:" + HASH_OTHER),
            ("doi-b.txt", HASH_V1),
        ]
    )
    monkeypatch.setattr(core, "doi_to_repository", lambda doi: repository)

    pup.load_registry_from_doi()

    assert repository.populate_calls == 1
    assert pup.registry == {
        "keep.txt": HASH_KEEP,
        "doi-a.txt": "md5:" + HASH_OTHER,
        "doi-b.txt": HASH_V1,
    }
    assert pup.urls == {"keep.txt": "https://custom.example/keep.txt"}


def test_load_registry_from_doi_failure_is_atomic(monkeypatch, tmp_path):
    """A failed DOI population leaves the registry unchanged."""
    pup = Pooch(
        path=tmp_path,
        base_url="doi:10.5281/zenodo.0000000/",
        registry={"keep.txt": HASH_KEEP},
    )
    repository = ExplodingRepository(
        [("partial.txt", HASH_V0)],
        fail_after=0,
        error=RuntimeError("api response malformed"),
    )
    monkeypatch.setattr(core, "doi_to_repository", lambda doi: repository)

    with pytest.raises(RuntimeError, match="api response malformed"):
        pup.load_registry_from_doi()

    assert pup.registry == {"keep.txt": HASH_KEEP}
    assert "partial.txt" not in pup.registry


def test_load_registry_from_doi_rejects_non_doi_base(tmp_path):
    """Non-DOI base URLs still raise ValueError before any import."""
    pup = Pooch(
        path=tmp_path,
        base_url="https://example.com/data/",
        registry={"keep.txt": HASH_KEEP},
    )
    with pytest.raises(ValueError, match="only implemented for DOIs"):
        pup.load_registry_from_doi()
    assert pup.registry == {"keep.txt": HASH_KEEP}


def test_is_available_passes_check_only_and_start_url(tmp_path):
    """The availability downloader receives check_only=True and the URL."""
    calls = []

    def check(url, output_file, pooch, check_only=False):
        calls.append(
            {
                "url": url,
                "output": output_file,
                "pooch": pooch,
                "check_only": check_only,
            }
        )
        return True

    pup = Pooch(
        path=tmp_path,
        base_url="https://remote.example/data/",
        registry={"a.txt": HASH_V0},
    )
    assert pup.is_available("a.txt", downloader=check) is True
    assert calls == [
        {
            "url": "https://remote.example/data/a.txt",
            "output": None,
            "pooch": pup,
            "check_only": True,
        }
    ]


def test_fetch_missing_entry_still_raises_value_error(tmp_path):
    """The frozen-entry path keeps the missing-registry ValueError."""
    pup = Pooch(
        path=tmp_path,
        base_url="https://remote.example/data/",
        registry={"a.txt": HASH_V0},
    )
    with pytest.raises(ValueError, match="not in the registry"):
        pup.fetch("does-not-exist.txt")


def test_blocked_old_download_cannot_overwrite_new_cache_after_digest_swap(
    tmp_path,
):
    """
    The central handoff guarantee: while an old fetch's download callback is
    blocked, a same-name digest import and a later fetch must both complete.
    When the old download finishes it is rejected with RuntimeError before
    touching the cache, so the newer cache entry survives.
    """
    cache = tmp_path / "cache"
    cache.mkdir()
    target = cache / "a.txt"
    pup = Pooch(
        path=cache,
        base_url="https://remote.example/data/",
        registry={"a.txt": HASH_V0},
    )

    entered = threading.Event()
    release_old = threading.Event()
    seen_urls = []
    old_downloader = make_downloader(
        CONTENT_V0, entered=entered, release=release_old, seen_urls=seen_urls
    )
    old_fetch = FetchThread(pup, "a.txt", downloader=old_downloader)
    old_fetch.start()
    assert entered.wait(5)

    # The in-flight fetch captured the start-of-call URL and digest.
    assert seen_urls == ["https://remote.example/data/a.txt"]

    # A successful import replaces the stored digest while the download waits.
    pup.load_registry(io.StringIO(f"a.txt {HASH_V1}\n"))
    assert pup.registry["a.txt"] == HASH_V1

    # A later fetch on the same instance uses the new entry and completes.
    later_path = pup.fetch("a.txt", downloader=make_downloader(CONTENT_V1))
    assert later_path == str(target)
    assert target.read_bytes() == CONTENT_V1

    # Let the old download finish its hash verification against HASH_V0.
    release_old.set()
    old_fetch.join(10)
    assert not old_fetch.is_alive()

    # The old fetch is aborted at the write guard: RuntimeError, no path.
    assert isinstance(old_fetch.error, RuntimeError)
    assert "a.txt" in str(old_fetch.error)
    assert old_fetch.path is None

    # The cache holds the later fetch's new content, not the old download,
    # and the rejected temp file was cleaned up.
    assert target.read_bytes() == CONTENT_V1
    assert [path.name for path in cache.iterdir()] == ["a.txt"]


def test_digest_changed_away_and_back_still_invalidates_fetch(tmp_path):
    """
    Two imports can restore the original digest string; the fetch that started
    on it must still fail because a digest change occurred after its start.
    """
    cache = tmp_path / "cache"
    cache.mkdir()
    target = cache / "a.txt"
    pup = Pooch(
        path=cache,
        base_url="https://remote.example/data/",
        registry={"a.txt": HASH_V0},
    )

    entered = threading.Event()
    release = threading.Event()
    fetch = FetchThread(
        pup,
        "a.txt",
        downloader=make_downloader(CONTENT_V0, entered, release),
    )
    fetch.start()
    assert entered.wait(5)

    pup.load_registry(io.StringIO(f"a.txt {HASH_V1}\n"))
    pup.load_registry(io.StringIO(f"a.txt {HASH_V0}\n"))
    # The stored string is again exactly what the fetch started with.
    assert pup.registry["a.txt"] == HASH_V0

    release.set()
    fetch.join(10)
    assert not fetch.is_alive()
    assert isinstance(fetch.error, RuntimeError)
    assert fetch.path is None
    assert not target.exists()


def test_cache_hit_with_post_start_digest_change_raises_runtime_error(
    monkeypatch, tmp_path
):
    """The hit-confirmation point also guards a cached matching file."""
    cache = tmp_path / "cache"
    cache.mkdir()
    target = cache / "a.txt"
    target.write_bytes(CONTENT_V0)
    pup = Pooch(
        path=cache,
        base_url="https://remote.example/data/",
        registry={"a.txt": HASH_V0},
    )

    entered = threading.Event()
    proceed = threading.Event()
    real_hash_matches = core.hash_matches

    def slow_hash_matches(path, known_hash, strict=False, source=None):
        entered.set()
        assert proceed.wait(10)
        return real_hash_matches(path, known_hash, strict=strict, source=source)

    monkeypatch.setattr(core, "hash_matches", slow_hash_matches)

    fetch = FetchThread(pup, "a.txt")
    fetch.start()
    assert entered.wait(5)

    # The fetch is inside the cache-hash check; swap the digest meanwhile.
    pup.load_registry(io.StringIO(f"a.txt {HASH_V1}\n"))
    proceed.set()
    fetch.join(10)
    assert not fetch.is_alive()

    assert isinstance(fetch.error, RuntimeError)
    assert fetch.path is None
    # A hit never rewrites the cache file.
    assert target.read_bytes() == CONTENT_V0


MATRIX_CASES = [
    pytest.param("digest_changed", "error", id="digest-change-fails"),
    pytest.param("digest_changed_back", "error", id="digest-change-back-fails"),
    pytest.param("url_only", "ok", id="url-only-change-keeps-fetch"),
    pytest.param("other_entry", "ok", id="other-entry-change-keeps-fetch"),
    pytest.param("same_digest", "ok", id="same-digest-reimport-keeps-fetch"),
    pytest.param("failed_import", "ok", id="failed-import-keeps-fetch"),
]


@pytest.mark.parametrize("case,expected", MATRIX_CASES)
def test_inflight_fetch_invalidation_matrix(tmp_path, case, expected):
    """
    Document exactly which registry changes invalidate a fetch in flight:

    * a successful import changing the entry's digest string (even back)
      -> RuntimeError at the cache write;
    * a URL-only change with the same digest, a change to another entry,
      re-importing the identical digest, or a failed import -> the fetch
      completes using its start-of-call entry.
    """
    cache = tmp_path / f"cache-{case}"
    cache.mkdir()
    target = cache / "a.txt"
    pup = Pooch(
        path=cache,
        base_url="https://remote.example/data/",
        registry={"a.txt": HASH_V0},
    )

    entered = threading.Event()
    release = threading.Event()
    seen_urls = []
    fetch = FetchThread(
        pup,
        "a.txt",
        downloader=make_downloader(
            CONTENT_V0, entered=entered, release=release, seen_urls=seen_urls
        ),
    )
    fetch.start()
    assert entered.wait(5)
    assert seen_urls == ["https://remote.example/data/a.txt"]

    if case == "digest_changed":
        pup.load_registry(io.StringIO(f"a.txt {HASH_V1}\n"))
    elif case == "digest_changed_back":
        pup.load_registry(io.StringIO(f"a.txt {HASH_V1}\n"))
        pup.load_registry(io.StringIO(f"a.txt {HASH_V0}\n"))
    elif case == "url_only":
        pup.load_registry(io.StringIO(f"a.txt {HASH_V0} https://new.example/a.txt\n"))
        assert pup.get_url("a.txt") == "https://new.example/a.txt"
        # The in-flight fetch keeps its start URL.
        assert seen_urls == ["https://remote.example/data/a.txt"]
    elif case == "other_entry":
        pup.load_registry(io.StringIO(f"b.txt {HASH_OTHER}\n"))
    elif case == "same_digest":
        pup.load_registry(io.StringIO(f"a.txt {HASH_V0}\n"))
    elif case == "failed_import":
        with pytest.raises(OSError, match="Invalid entry in Pooch registry"):
            pup.load_registry(
                io.StringIO(f"a.txt {HASH_V0}\n" + "a.txt one two three four\n")
            )
    else:  # pragma: no cover - defensive
        raise AssertionError(f"unknown matrix case {case}")

    release.set()
    fetch.join(10)
    assert not fetch.is_alive()

    if expected == "error":
        assert isinstance(fetch.error, RuntimeError), fetch.error
        assert fetch.path is None
        assert not target.exists()
    else:
        assert fetch.error is None, fetch.error
        assert fetch.path == str(target)
        assert target.read_bytes() == CONTENT_V0


def test_processor_fetch_keeps_existing_conventions_after_digest_change(
    tmp_path,
):
    """Processor fetches keep their conventions and are not guarded."""
    cache = tmp_path / "cache"
    cache.mkdir()
    target = cache / "a.txt"
    pup = Pooch(
        path=cache,
        base_url="https://remote.example/data/",
        registry={"a.txt": HASH_V0},
    )

    def processor(path, action, pooch):  # pylint: disable=unused-argument
        return ("processed", path, action)

    entered = threading.Event()
    release = threading.Event()
    fetch = FetchThread(
        pup,
        "a.txt",
        processor=processor,
        downloader=make_downloader(CONTENT_V0, entered, release),
    )
    fetch.start()
    assert entered.wait(5)

    # The digest is swapped while the processor-backed download is waiting.
    pup.load_registry(io.StringIO(f"a.txt {HASH_V1}\n"))

    release.set()
    fetch.join(10)
    assert not fetch.is_alive()

    # Processor fetches follow the old conventions: the verified download
    # is published and the processor result is returned, no RuntimeError.
    assert fetch.error is None, fetch.error
    assert fetch.path == ("processed", str(target), "download")
    assert target.read_bytes() == CONTENT_V0
