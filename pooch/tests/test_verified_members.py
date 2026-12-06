# Copyright (c) 2018 The Pooch Developers.
# Distributed under the terms of the BSD 3-Clause License.
# SPDX-License-Identifier: BSD-3-Clause
#
# This code is part of the Fatiando a Terra project (https://www.fatiando.org)
#
"""
Test the ``verified_members`` option of the Unzip/Untar processors.

All tests use the ``store.zip`` and ``store.tar.gz`` fixtures shipped with the
repository and never access the network.
"""

import hashlib
import io
import json
import multiprocessing as mp
import os
import shutil
import tarfile
import zipfile
from pathlib import Path

import pytest

from .. import Pooch, retrieve
from ..processors import Unzip, Untar, _manifest_identity
from ..hashes import file_hash

from .utils import check_tiny_data, pooch_test_registry

DATA_DIR = Path(__file__).parent / "data"
ZIP_FIXTURE = DATA_DIR / "store.zip"
TAR_FIXTURE = DATA_DIR / "store.tar.gz"

REGISTRY = pooch_test_registry()
ZIP_HASH = REGISTRY["store.zip"]
TAR_HASH = REGISTRY["store.tar.gz"]
MEMBER_HASH = REGISTRY["tiny-data.txt"]  # both store members have this content

MANIFEST = {
    "store/tiny-data.txt": MEMBER_HASH,
    "store/subdir/tiny-data.txt": MEMBER_HASH,
}


def _canonical_manifest_id(manifest):
    return hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _copy_downloader(fixture):
    """Build a downloader that copies a local fixture into the temp target."""

    def downloader(url, fname, pooch=None, **kwargs):
        shutil.copyfile(str(fixture), str(fname))

    return downloader


@pytest.fixture
def store_cache(tmp_path):
    """A cache directory with both store archives pre-seeded."""
    cache = tmp_path / "cache"
    cache.mkdir()
    shutil.copyfile(ZIP_FIXTURE, cache / "store.zip")
    shutil.copyfile(TAR_FIXTURE, cache / "store.tar.gz")
    return cache


@pytest.mark.parametrize(
    "processor_cls,archive_name,archive_hash,format_name",
    [
        (Unzip, "store.zip", ZIP_HASH, "zip"),
        (Untar, "store.tar.gz", TAR_HASH, "tar"),
    ],
    ids=["Unzip", "Untar"],
)
def test_verified_members_returns_sorted_absolute_paths(
    store_cache, processor_cls, archive_name, archive_hash, format_name
):
    """Returned paths are sorted, absolute and hash-verified."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={archive_name: archive_hash},
    )
    paths = pup.fetch(
        archive_name, processor=processor_cls(verified_members=dict(MANIFEST))
    )

    manifest_id = _canonical_manifest_id(MANIFEST)
    expected = [
        str(
            store_cache
            / (archive_name + ".verified")
            / format_name
            / archive_hash
            / manifest_id
            / member
        )
        for member in sorted(MANIFEST)
    ]
    assert paths == expected
    assert all(os.path.isabs(path) for path in paths)
    # The exact list above is built from sorted(MANIFEST), so the order is
    # by full member name: store/subdir/... before store/...
    assert [p.replace("\\", "/").split("/store/", 1)[1] for p in paths] == [
        "subdir/tiny-data.txt",
        "tiny-data.txt",
    ]
    for path in paths:
        check_tiny_data(path)
        assert file_hash(path) == MEMBER_HASH


@pytest.mark.parametrize(
    "processor_cls,archive_name,archive_hash",
    [
        (Unzip, "store.zip", ZIP_HASH),
        (Untar, "store.tar.gz", TAR_HASH),
    ],
    ids=["Unzip", "Untar"],
)
def test_verified_members_reuse_after_repeat_reopen_and_archive_deletion(
    store_cache, processor_cls, archive_name, archive_hash
):
    """Sets survive repeats, Pooch reopen and archive deletion."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={archive_name: archive_hash},
    )
    paths = pup.fetch(
        archive_name, processor=processor_cls(verified_members=dict(MANIFEST))
    )

    # A second call with a fresh processor returns the very same paths.
    assert (
        pup.fetch(
            archive_name, processor=processor_cls(verified_members=dict(MANIFEST))
        )
        == paths
    )

    # Remove the original archive. A spy downloader must never be invoked as
    # long as the delivered member set verifies.
    os.remove(store_cache / archive_name)
    downloads = []

    def spy_downloader(url, fname, pooch=None, **kwargs):
        downloads.append(url)
        raise AssertionError("downloader should not be called for a valid set")

    assert (
        pup.fetch(
            archive_name,
            processor=processor_cls(verified_members=dict(MANIFEST)),
            downloader=spy_downloader,
        )
        == paths
    )
    assert downloads == []

    # Reopen Pooch from disk (new instance) with the archive still missing.
    reopened = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={archive_name: "sha256:" + archive_hash},
    )
    assert (
        reopened.fetch(
            archive_name,
            processor=processor_cls(verified_members=dict(MANIFEST)),
            downloader=spy_downloader,
        )
        == paths
    )
    assert downloads == []
    for path in paths:
        check_tiny_data(path)


@pytest.mark.parametrize(
    "processor_cls,archive_name,fixture,archive_hash",
    [
        (Unzip, "store.zip", ZIP_FIXTURE, ZIP_HASH),
        (Untar, "store.tar.gz", TAR_FIXTURE, TAR_HASH),
    ],
    ids=["Unzip", "Untar"],
)
def test_verified_members_repairs_corruption(
    store_cache, processor_cls, archive_name, fixture, archive_hash
):
    """Corrupted or deleted delivered members are rebuilt at the same paths."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={archive_name: archive_hash},
    )
    paths = pup.fetch(
        archive_name, processor=processor_cls(verified_members=dict(MANIFEST))
    )

    # Corrupt one file and delete another while the archive is still present.
    with open(paths[0], "wb") as output:
        output.write(b"this file was corrupted externally")
    os.remove(paths[1])

    repaired = pup.fetch(
        archive_name, processor=processor_cls(verified_members=dict(MANIFEST))
    )
    assert repaired == paths
    for path in paths:
        check_tiny_data(path)
        assert file_hash(path) == MEMBER_HASH

    # Now also remove the archive and corrupt a member: the standard fetch
    # rules obtain the archive via the provided local downloader and the set
    # is rebuilt at the same stable paths.
    os.remove(store_cache / archive_name)
    with open(paths[0], "wb") as output:
        output.write(b"corrupted again")

    rebuilt = pup.fetch(
        archive_name,
        processor=processor_cls(verified_members=dict(MANIFEST)),
        downloader=_copy_downloader(fixture),
    )
    assert rebuilt == paths
    for path in paths:
        check_tiny_data(path)


def test_different_manifests_use_disjoint_stable_sets(store_cache):
    """Switching manifest never rewrites earlier returned paths."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={"store.zip": ZIP_HASH},
    )
    manifest_top = {"store/tiny-data.txt": MEMBER_HASH}
    manifest_subdir = {"store/subdir/tiny-data.txt": MEMBER_HASH}

    paths_top = pup.fetch(
        "store.zip", processor=Unzip(verified_members=dict(manifest_top))
    )
    paths_subdir = pup.fetch(
        "store.zip", processor=Unzip(verified_members=dict(manifest_subdir))
    )
    paths_all = pup.fetch("store.zip", processor=Unzip(verified_members=dict(MANIFEST)))

    assert len(paths_top) == 1
    assert len(paths_subdir) == 1
    assert len(paths_all) == 2
    assert paths_top != paths_subdir
    assert set(paths_top).isdisjoint(paths_subdir)

    # Earlier delivered paths are still there and still correct.
    for path in paths_top + paths_subdir:
        assert os.path.isfile(path)
        assert file_hash(path) == MEMBER_HASH

    # Reusing a subset manifest returns the same subset paths.
    assert (
        pup.fetch("store.zip", processor=Unzip(verified_members=dict(manifest_top)))
        == paths_top
    )


def test_changed_archive_digest_uses_new_set_but_keeps_old_paths(store_cache):
    """A new archive digest with the same manifest is verified separately."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={"store.zip": ZIP_HASH},
    )
    old_paths = pup.fetch("store.zip", processor=Unzip(verified_members=dict(MANIFEST)))

    # Rebuild the zip with the same members but different archive bytes.
    new_archive = store_cache / "store-rebuilt.zip"
    with zipfile.ZipFile(ZIP_FIXTURE, "r") as source, zipfile.ZipFile(
        new_archive, "w", zipfile.ZIP_DEFLATED
    ) as target:
        for member in MANIFEST:
            target.writestr(member, source.read(member))
    new_hash = file_hash(str(new_archive))
    assert new_hash != ZIP_HASH

    shutil.copyfile(new_archive, store_cache / "store.zip")
    pup.registry["store.zip"] = new_hash

    new_paths = pup.fetch("store.zip", processor=Unzip(verified_members=dict(MANIFEST)))
    assert new_paths != old_paths
    for path in new_paths:
        assert file_hash(path) == MEMBER_HASH
    # The previously delivered set was not rewritten or removed.
    for path in old_paths:
        assert os.path.isfile(path)
        assert file_hash(path) == MEMBER_HASH


@pytest.mark.parametrize(
    "bad_manifest",
    [
        {},
        [],
        {"a//b": MEMBER_HASH},
        {"/a/b": MEMBER_HASH},
        {"a/./b": MEMBER_HASH},
        {"a/../b": MEMBER_HASH},
        {"a/b/": MEMBER_HASH},
        {"a\\b": MEMBER_HASH},
        {"store/tiny-data.txt": "A" * 64},
        {"store/tiny-data.txt": MEMBER_HASH[:-1]},
        {"store/tiny-data.txt": "not-hex"},
        {1: MEMBER_HASH},
        {"store/tiny-data.txt": 1234},
    ],
    ids=[
        "empty",
        "not-a-dict",
        "empty-segment",
        "leading-slash",
        "dot-segment",
        "dotdot-segment",
        "trailing-slash",
        "backslash",
        "uppercase-hash",
        "short-hash",
        "non-hex-hash",
        "non-string-key",
        "non-string-value",
    ],
)
def test_invalid_manifest_raises_value_error(store_cache, bad_manifest):
    """Malformed manifests are rejected with ValueError."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={"store.zip": ZIP_HASH},
    )
    with pytest.raises(ValueError):
        pup.fetch("store.zip", processor=Unzip(verified_members=bad_manifest))


def test_verified_members_conflicts_with_members_and_extract_dir(store_cache):
    """verified_members requires members and extract_dir to be None."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={"store.zip": ZIP_HASH},
    )
    with pytest.raises(ValueError, match="members"):
        pup.fetch(
            "store.zip",
            processor=Unzip(members=["store/tiny-data.txt"], verified_members=MANIFEST),
        )
    with pytest.raises(ValueError, match="extract_dir"):
        pup.fetch(
            "store.zip",
            processor=Unzip(extract_dir="custom", verified_members=MANIFEST),
        )


@pytest.mark.parametrize(
    "registry_hash",
    [ZIP_HASH, "sha256:" + ZIP_HASH, "SHA256:" + ZIP_HASH],
    ids=["bare", "lower-prefix", "upper-prefix"],
)
def test_registry_sha256_forms_accepted(store_cache, registry_hash):
    """Bare SHA-256 and sha256:-prefixed registry entries are accepted."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={"store.zip": registry_hash},
    )
    paths = pup.fetch("store.zip", processor=Unzip(verified_members=dict(MANIFEST)))
    assert len(paths) == 2
    for path in paths:
        check_tiny_data(path)


@pytest.mark.parametrize(
    "bad_registry_hash",
    [
        "md5:" + "d" * 32,
        "sha1:" + "a" * 40,
        None,
        "not-a-hash",
        "sha256:too-short",
        "md5" + ZIP_HASH,
    ],
    ids=["md5", "sha1", "none", "garbage", "short-prefix", "missing-colon-alg"],
)
def test_registry_must_be_sha256(store_cache, bad_registry_hash):
    """Non-SHA-256 registry entries raise ValueError before any download."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={"store.zip": bad_registry_hash},
    )
    with pytest.raises(ValueError):
        pup.fetch("store.zip", processor=Unzip(verified_members=dict(MANIFEST)))


@pytest.mark.parametrize(
    "processor_cls,archive_name",
    [(Unzip, "store.zip"), (Untar, "store.tar.gz")],
    ids=["Unzip", "Untar"],
)
def test_missing_member_raises_value_error(store_cache, processor_cls, archive_name):
    """A manifest key absent from the archive raises ValueError."""
    archive_hash = ZIP_HASH if archive_name == "store.zip" else TAR_HASH
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={archive_name: archive_hash},
    )
    with pytest.raises(ValueError, match="not present"):
        pup.fetch(
            archive_name,
            processor=processor_cls(verified_members={"does/not/exist.txt": "0" * 64}),
        )


@pytest.mark.parametrize(
    "processor_cls,archive_name,archive_hash,format_name",
    [
        (Unzip, "store.zip", ZIP_HASH, "zip"),
        (Untar, "store.tar.gz", TAR_HASH, "tar"),
    ],
    ids=["Unzip", "Untar"],
)
def test_member_digest_mismatch_raises_and_publishes_nothing(
    store_cache, processor_cls, archive_name, archive_hash, format_name
):
    """A wrong member digest raises and no incomplete set is delivered."""
    bad_manifest = dict(MANIFEST)
    bad_manifest["store/tiny-data.txt"] = "0" * 64
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={archive_name: archive_hash},
    )
    with pytest.raises(ValueError, match="mismatch"):
        pup.fetch(archive_name, processor=processor_cls(verified_members=bad_manifest))
    manifest_id = _canonical_manifest_id(bad_manifest)
    delivery = (
        store_cache
        / (archive_name + ".verified")
        / format_name
        / archive_hash
        / manifest_id
    )
    assert not delivery.exists()
    # No staging directories left behind.
    verified_root = store_cache / (archive_name + ".verified")
    leftovers = [
        name
        for root, dirs, _ in os.walk(str(verified_root))
        for name in dirs
        if name.startswith(".stage-verified-") or name.startswith(".old-verified-")
    ]
    assert leftovers == []


def test_matching_is_by_exact_full_member_name(store_cache):
    """Prefixes and directory names must not match archive members."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={"store.zip": ZIP_HASH},
    )
    # 'store' is only a directory entry ('store/'), not a regular member.
    with pytest.raises(ValueError, match="not present"):
        pup.fetch(
            "store.zip",
            processor=Unzip(verified_members={"store": MEMBER_HASH}),
        )
    # A name that is a prefix of a real member is not the same member.
    with pytest.raises(ValueError, match="not present"):
        pup.fetch(
            "store.zip",
            processor=Unzip(verified_members={"store/tiny-data": MEMBER_HASH}),
        )


def test_tar_directory_member_is_rejected(tmp_path):
    """A directory entry named in the manifest is not a regular file."""
    archive = tmp_path / "dirs.tar.gz"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        directory = tarfile.TarInfo("adir")
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o755
        tar.addfile(directory)
        payload = b"hello\n"
        member = tarfile.TarInfo("adir/f.txt")
        member.size = len(payload)
        member.mode = 0o644
        tar.addfile(member, io.BytesIO(payload))
    archive.write_bytes(buffer.getvalue())

    pup = Pooch(
        path=tmp_path,
        base_url="https://example.invalid/",
        registry={"dirs.tar.gz": file_hash(str(archive))},
    )
    with pytest.raises(ValueError, match="regular file"):
        pup.fetch(
            "dirs.tar.gz",
            processor=Untar(verified_members={"adir": "a" * 64}),
        )


@pytest.mark.parametrize(
    "processor_cls,archive_name,mode",
    [
        (Untar, "dup.tar", "tar"),
        (Unzip, "dup.zip", "zip"),
    ],
    ids=["Untar-duplicate", "Unzip-duplicate"],
)
def test_duplicate_member_names_raise_value_error(
    tmp_path, processor_cls, archive_name, mode
):
    """Archives with repeated exact member names are rejected."""
    if mode == "tar":
        archive = tmp_path / archive_name
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for payload in (b"one", b"two"):
                info = tarfile.TarInfo("dup.txt")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
        archive.write_bytes(buffer.getvalue())
    else:
        archive = tmp_path / archive_name
        with zipfile.ZipFile(str(archive), "w") as zip_file:
            zip_file.writestr("dup.txt", "one")
            zip_file.writestr("dup.txt", "two")

    pup = Pooch(
        path=tmp_path,
        base_url="https://example.invalid/",
        registry={archive_name: file_hash(str(archive))},
    )
    digest = hashlib.sha256(b"one").hexdigest()
    with pytest.raises(ValueError, match="appear"):
        pup.fetch(
            archive_name,
            processor=processor_cls(verified_members={"dup.txt": digest}),
        )


def test_failed_rebuild_leaves_previous_delivery_intact(store_cache):
    """A failed atomic rebuild must not modify an already delivered set."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={"store.zip": ZIP_HASH},
    )
    processor = Unzip(verified_members=dict(MANIFEST))
    paths = pup.fetch("store.zip", processor=processor)
    delivery_dir = os.path.dirname(os.path.dirname(os.path.dirname(paths[0])))
    sentinel = Path(delivery_dir) / "sentinel.txt"
    sentinel.write_text("keep me")

    bad_manifest = dict(MANIFEST)
    bad_manifest["store/tiny-data.txt"] = "f" * 64
    with pytest.raises(ValueError, match="mismatch"):
        processor._build_delivery(
            str(store_cache / "store.zip"), delivery_dir, bad_manifest
        )

    # The previous delivery directory and its files were not touched.
    assert sentinel.read_text() == "keep me"
    for path in paths:
        assert file_hash(path) == MEMBER_HASH
    assert len(list(Path(delivery_dir).rglob(".stage-verified-*"))) == 0


def test_verified_members_none_keeps_legacy_behaviour(store_cache):
    """Passing verified_members=None (default) uses the original unpacking."""
    pup = Pooch(
        path=store_cache,
        base_url="https://example.invalid/data/",
        registry={"store.zip": ZIP_HASH, "store.tar.gz": TAR_HASH},
    )
    zip_paths = pup.fetch("store.zip", processor=Unzip())
    assert sorted(
        os.path.relpath(p, str(store_cache / "store.zip.unzip")) for p in zip_paths
    ) == [
        os.path.join("store", "subdir", "tiny-data.txt"),
        os.path.join("store", "tiny-data.txt"),
    ]
    for path in zip_paths:
        check_tiny_data(path)

    tar_paths = pup.fetch("store.tar.gz", processor=Untar())
    assert all(p.startswith(str(store_cache / "store.tar.gz.untar")) for p in tar_paths)
    for path in tar_paths:
        check_tiny_data(path)


def test_retrieve_with_verified_members(tmp_path):
    """The processor works through pooch.retrieve with a local downloader."""
    paths = retrieve(
        url="https://example.invalid/store.zip",
        known_hash=ZIP_HASH,
        fname="store.zip",
        path=str(tmp_path / "cache"),
        processor=Unzip(verified_members=dict(MANIFEST)),
        downloader=_copy_downloader(ZIP_FIXTURE),
    )
    assert isinstance(paths, list)
    assert len(paths) == len(MANIFEST)
    # Paths are sorted by member name and point at the extracted members.
    for path, member in zip(paths, sorted(MANIFEST)):
        assert os.path.isabs(path)
        assert path.replace("\\", "/").endswith("/" + member)
        check_tiny_data(path)
        assert file_hash(path) == MEMBER_HASH


def _concurrency_worker(payload):
    cache_dir, archive_name, archive_hash, manifest = payload
    import pooch  # imported inside the worker for spawn/fork safety

    pup = pooch.Pooch(
        path=cache_dir,
        base_url="https://example.invalid/data/",
        registry={archive_name: archive_hash},
    )
    processor_cls = pooch.Unzip if archive_name.endswith(".zip") else pooch.Untar
    return pup.fetch(
        archive_name, processor=processor_cls(verified_members=dict(manifest))
    )


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork start method unavailable")
@pytest.mark.parametrize(
    "archive_name,fixture,archive_hash",
    [("store.zip", ZIP_FIXTURE, ZIP_HASH), ("store.tar.gz", TAR_FIXTURE, TAR_HASH)],
    ids=["zip", "tar"],
)
def test_concurrent_processes_return_same_paths(
    tmp_path, archive_name, fixture, archive_hash
):
    """Concurrent processes return the same complete path set."""
    cache = tmp_path / "cache"
    cache.mkdir()
    shutil.copyfile(fixture, cache / archive_name)

    ctx = mp.get_context("fork")
    payload = [(str(cache), archive_name, archive_hash, MANIFEST)] * 4
    with ctx.Pool(processes=4) as pool:
        results = pool.map(_concurrency_worker, payload)

    assert all(result == results[0] for result in results)
    assert len(results[0]) == len(MANIFEST)
    for path in results[0]:
        assert os.path.isfile(path)
        check_tiny_data(path)

    # A subsequent in-process fetch returns the same deterministic paths.
    pup = Pooch(
        path=cache,
        base_url="https://example.invalid/data/",
        registry={archive_name: archive_hash},
    )
    processor_cls = Unzip if archive_name.endswith(".zip") else Untar
    assert (
        pup.fetch(
            archive_name, processor=processor_cls(verified_members=dict(MANIFEST))
        )
        == results[0]
    )


def test_manifest_identity_is_order_independent():
    """The cache identity does not depend on dict insertion order."""
    reversed_manifest = {
        member: digest for member, digest in reversed(list(MANIFEST.items()))
    }
    assert _manifest_identity(MANIFEST) == _manifest_identity(reversed_manifest)
